"""Bundle provenance, activation boundaries and real, isolated driver execution."""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import subprocess
import sys
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from context_collectors.registry import set_builtin_module_config
from context_eval import bundled_connectors as bundles
from context_eval import bundled_scope as scope
from context_eval.bundled_connectors_router import register_bundled_connectors
from context_eval.plugin_conformance import _SandboxIngestServer
from context_eval.plugin_manager import ConnectorManifest, PluginManager
from context_eval.security import LocalhostSecurityMiddleware
from context_hub.mobile_export import export_mobile_snapshot
from context_hub.remote_mcp import _execute_cloud_tool

FILES = scope.PREFIX + "filesystem"
BASE = "/api/plugins/bundled"


@pytest.fixture()
def manager(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    for key in ("HOME", "CFFIXED_USER_HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(root))
    monkeypatch.setenv("CODEX_HOME", str(root / "codex"))
    monkeypatch.setenv("RAW_MEMORY_DATA_DIR", str(root / "hub"))
    monkeypatch.setenv("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
    return PluginManager(root / "hub")


@pytest.fixture()
def files(manager):
    directory = manager.root.parent / "Project Notes"
    directory.mkdir()
    return directory


def _config(files):
    return {"watch_paths": [str(files)]}


def _config_path(manager):
    return manager.root / "plugin_configs" / f"{FILES}.json"


def _client(manager, events):
    app = FastAPI()
    app.add_middleware(LocalhostSecurityMiddleware)
    router = APIRouter()
    register_bundled_connectors(
        router,
        manager,
        invalidate_doctors=lambda: events.append("doctors"),
        invalidate_plugins=lambda **kw: events.append(kw),
    )
    app.include_router(router)
    return TestClient(app, base_url="http://127.0.0.1")


def test_catalog_is_inert_and_uses_only_the_reviewed_sources(manager, monkeypatch):
    def reject(*args, **kwargs):
        pytest.fail("catalog or initial schedule executed a plugin")

    monkeypatch.setattr(manager, "run_action", reject)
    items = bundles.list_bundled(manager)
    assert not manager.root.exists()
    assert not manager.run_scheduled_sync_cycle(force=True).get("ran")
    assert len(items) == len({i["source_namespace"] for i in items}) == 13
    assert {i["source_namespace"] for i in items if i["builtin"]} == {
        "dev.github",
        "calendar.local",
        "notes.obsidian",
    }
    assert all(not i["installed"] and not i["enabled"] for i in items)
    assert all(i["default_device_bound"] is True for i in items)
    assert "wechat" not in str(items).lower()
    lock = bundles._lock()
    for item in items:
        slug = item["id"].removeprefix(scope.PREFIX)
        raw, _ = bundles._archive(slug, lock)
        assert bundles._archive(slug, lock)[0] == raw
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            assert set(zf.namelist()) == {
                "LICENSE",
                "manifest.json",
                "scripts/bundled_sync.py",
                "scripts/bundled_scope.py",
                "scripts/rm_plugin_sdk.py",
            }
            m = ConnectorManifest.model_validate_json(zf.read("manifest.json"))
            assert m.default_device_bound and m.default_privacy == "shareable"
            assert not m.daemon and not m.env_passthrough
            assert [a.id for a in m.actions] == ["sync"]
            for name in zf.namelist():
                if name.endswith(".py"):
                    code = zf.read(name).decode()
                    compile(code, name, "exec")
                    assert "orca" not in code.lower()
                    assert "wechat" not in code.lower()
        for field in item["settings_schema"]:
            assert {
                "type",
                "label",
                "key",
                "required",
                "default",
                "secret",
                "options",
            } <= field.keys()
            assert not field["secret"]


def test_recovery_sources_do_not_expand_the_catalog_or_replace_the_delivery_sdk(manager):
    lock = bundles._lock()
    changed = {"github", "mail", "lark-docs"}
    versions = {
        r["id"].removeprefix(scope.PREFIX): r["version"] for r in bundles.list_bundled(manager)
    }
    assert set(versions) == set(lock["packages"]) == set(scope.FIELDS)
    assert {slug for slug, version in versions.items() if version == "0.3.4"} == changed
    assert lock["recovery_version"] == "0.3.4"
    # Removing exactly the pinned receipt additions restores the reviewed delivery SDK.
    sdk = manager.root.parent / "rm_plugin_sdk.py"
    sdk.write_bytes(bundles._asset("rm_plugin_sdk.py.txt", lock))
    name = "sdk-capture-receipt.patch"
    patch = (Path(__file__).resolve().parents[1] / "scripts" / "connector_backports" / name).read_bytes()
    assert hashlib.sha256(patch).hexdigest() == lock["backports"][name]
    subprocess.run(
        ["git", "apply", "--no-index", "--reverse", "-p2", "-"], cwd=sdk.parent, input=patch, check=True
    )
    assert hashlib.sha256(sdk.read_bytes()).hexdigest() == lock["upstream_sha256"]["sdk/rm_plugin_sdk.py"]
    assert set(lock["recovery_sha256"]) == {
        "LICENSE",
        "release-set.json",
        "sdk/rm_plugin_sdk.py",
        *(
            f"plugins/{scope.PREFIX}{slug}/{name}"
            for slug in changed
            for name in ("manifest.json", "scripts/rm_plugin_sdk.py", "scripts/sync.py")
        ),
    }
    assert not any("weread" in key or "wechat" in key for key in lock["files"])


def test_gmail_opt_in_is_separate_and_old_approval_stays_unchanged(manager):
    pid = scope.PREFIX + "mail"
    assert (
        next(f for f in scope.FIELDS["mail"] if f["key"] == "enable_gmail_api")["default"] is False
    )
    legacy = {"enable_gmail_cli": True, "enable_lark_mail_cli": False, "mail_dirs": []}
    bundles.connect_bundled(manager, pid, legacy)
    runtime = _runtime(manager, pid)
    assert json.loads(runtime.config_path.read_text()) == legacy
    assert runtime.load_config({"enable_gmail_api": True})["enable_gmail_api"] is False
    for invalid in (
        {"enable_gmail_api": True},
        {"enable_gmail_api": "yes"},
        {"gmail_query": "newer_than:90d"},
        {"days_back": "90"},
    ):
        with pytest.raises(scope.ScopeError):
            manager.save_config(pid, invalid)
        assert json.loads(runtime.config_path.read_text()) == legacy
    manager.save_config(pid, {"enable_gmail_cli": False, "enable_gmail_api": True})
    with pytest.raises(PermissionError, match="privacy_review_required"):
        runtime.ensure_active()
    options = _runtime(manager, pid).load_config({})
    assert options["enable_gmail_api"] and not options["enable_gmail_cli"]
    assert options["gmail_query"] == "newer_than:14d -in:trash -in:spam"


def test_owner_activation_requires_confirmation_and_never_executes_or_leaks(
    manager, files, monkeypatch
):
    events = []
    monkeypatch.setattr(manager, "run_action", lambda *a, **kw: pytest.fail("unexpected sync"))
    path = f"{BASE}/{FILES}/connect"
    body = {"config": _config(files), "confirm": True}
    with _client(manager, events) as client:
        assert len(client.get(BASE).json()["items"]) == 13
        for origin in ("null", "https://example.invalid", "chrome-extension://" + "a" * 32):
            assert client.post(path, json=body, headers={"Origin": origin}).status_code == 403
        assert client.post(path, json={**body, "confirm": "true"}).status_code == 422
        res = client.post(path, json={"config": body["config"]})
        assert res.status_code == 400 and res.json()["detail"]["code"] == "confirmation_required"
        res = client.post(path, json={**body, "config": {"watch_paths": ["/nonexistent-secret"]}})
        assert res.status_code == 422 and "nonexistent-secret" not in res.text
        assert res.json()["detail"] == {"code": "invalid_scope", "field": "watch_paths"}
        assert client.post(f"{BASE}/unknown/connect", json=body).status_code == 404
        assert not events and not manager.root.exists()
        res = client.post(path, json=body)
        assert res.status_code == 200 and res.json()["enabled"]
        assert str(files) not in res.text
        assert events == ["doctors", {"invalidate_procs": True}]
        first = client.get(BASE).json()["items"][0]
        assert first["id"] == FILES and first["installed"] and first["enabled"]
        assert str(files) not in str(first)
        assert _config_path(manager).stat().st_mode & 0o777 == 0o600
        assert manager._load_state()["meta"][FILES]["sha256_verified"] is True
        res = client.post(path, json=body)
        assert res.status_code == 409 and res.json()["detail"]["code"] == "already_installed"
        assert len(events) == 2


@pytest.mark.parametrize(
    ("slug", "config"),
    [
        ("lark-im", {}),
        ("lark-im", {"allow_chat_ids": ["*"]}),
        ("lark-im", {"allow_chat_ids": ["oc_one"], "exclude_chat_ids": ["oc_one"]}),
        (
            "lark-calendar",
            {"sync_calendar": False, "sync_tasks": True, "calendar_ids": ["primary"]},
        ),
        ("lark-meetings", {"include_transcript": True}),
        ("lark-docs", {"wiki_space_ids": ["--help"]}),
        ("github", {"repos": ["owner/../../private"]}),
        ("git-local", {"scan_roots": ["/"]}),
        ("apple-calendar", {"use_apple_calendar_jxa": False}),
        ("obsidian", {"vault_paths": " "}),
        ("filesystem", {"watch_paths": []}),
        ("linear", {"auth_mode": "export_only"}),
        ("linear", {"auth_mode": "auto"}),
        ("releases", {}),
        ("releases", {"vercel_projects": ["-v"]}),
        ("mail", {}),
        ("mail", {"enable_gmail_cli": "yes"}),
        ("mail", {"read_apple_mail_emlx": True}),
        ("things", {"sqlite_db_path": "/tmp/private"}),
    ],
)
def test_no_unscoped_or_implicit_access(slug, config, manager):
    with pytest.raises(scope.ScopeError):
        scope.normalize_scope(slug, config, manager.root)
    assert not manager.root.exists()


def test_directory_guard_includes_ancestors_and_hub(manager, files):
    home = manager.root.parent
    paths = [
        home,
        manager.root,
        manager.root / "private",
        home / ".ssh",
        home / "Library" / "Mail",
        files / "link",
    ]
    for path in paths[:-1]:
        path.mkdir(parents=True, exist_ok=True)
    folder = home / "other"
    (folder / "child").mkdir(parents=True)
    paths[-1].symlink_to(folder, target_is_directory=True)
    for path in [*paths, paths[-1] / "child", "/", ".", files / ".." / "other"]:
        with pytest.raises(scope.ScopeError):
            scope.normalize_scope("filesystem", _config(path), manager.root)
    assert scope.normalize_scope("filesystem", {"watch_paths": "~/Project Notes"}, manager.root)[
        "watch_paths"
    ] == [str(files)]


def test_existing_install_or_custom_scope_is_not_overwritten(manager, files):
    bundles.connect_bundled(manager, FILES, _config(files))
    saved = _config_path(manager)
    data = saved.read_bytes()
    manager.set_enabled(FILES, False)
    with pytest.raises(bundles.BundleError, match="already_installed"):
        bundles.connect_bundled(manager, FILES, _config(files))
    assert not bundles.list_bundled(manager)[0]["enabled"] and saved.read_bytes() == data
    manager.uninstall_plugin(FILES)
    with pytest.raises(bundles.BundleError, match="existing_config"):
        bundles.connect_bundled(manager, FILES, {**_config(files), "extract_text_preview": True})
    assert saved.read_bytes() == data
    bundles.connect_bundled(manager, FILES, _config(files))
    manager.uninstall_plugin(FILES)
    saved.write_text('{"default_privacy_override":"local_only"}')
    with pytest.raises(bundles.BundleError, match="existing_config"):
        bundles.connect_bundled(manager, FILES, _config(files))
    assert saved.read_text() == '{"default_privacy_override":"local_only"}'


def test_existing_namespace_cannot_be_replaced(manager, files):
    bundles.connect_bundled(manager, FILES, _config(files))
    old = manager.plugins_dir / "legacy-connector"
    (manager.plugins_dir / FILES).rename(old)
    manifest = old / "manifest.json"
    record = {**json.loads(manifest.read_text()), "id": old.name}
    manifest.write_text(json.dumps(record))
    with pytest.raises(bundles.BundleError, match="namespace_conflict"):
        bundles.connect_bundled(manager, FILES, _config(files))
    assert json.loads(manifest.read_text()) == record


def _community_copy(**overrides):
    # Synthetic manifest only. No downloaded or executable connector.
    manifest = {
        "id": FILES,
        "source_namespace": "files.local",
        "name": "Sample",
        "version": "9.0",
        "schema_version": 2,
        **overrides,
    }
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
    return archive.getvalue()


@pytest.mark.parametrize("via_directory", [False, True])
@pytest.mark.parametrize(
    "change", [{}, {"source_namespace": "other.test"}, {"id": "another-driver", "replaces": [FILES]}]
)
def test_community_cannot_replace_bundled_owner(manager, files, via_directory, change):
    bundles.connect_bundled(manager, FILES, _config(files))
    manager.set_enabled(FILES, False)
    (manager.plugins_dir / FILES / "checkpoint.json").write_text('{"position":42}')
    original = manager.root / "raw" / "sample.jsonl"
    original.parent.mkdir(exist_ok=True)
    original.write_text('{"sample":true}\n')

    def snapshot():
        return {f: f.read_bytes() for f in manager.root.rglob("*") if f.is_file()}

    before = snapshot()
    payload = _community_copy(**change)
    with pytest.raises(ValueError, match="随应用提供"):
        if via_directory:
            with zipfile.ZipFile(io.BytesIO(payload)) as zf:
                (files / "manifest.json").write_bytes(zf.read("manifest.json"))
            manager.install_from_local_dir(files)
        else:
            manager.install_from_zip_bytes(payload)
    assert snapshot() == before


def test_community_rechecks_owner_under_lock(manager, files, monkeypatch):
    original = manager._daemon_lock
    intervened = False

    def interleave(pid):
        nonlocal intervened
        if pid == FILES and not intervened:
            intervened = True
            bundles.connect_bundled(manager, FILES, _config(files))
        return original(pid)

    monkeypatch.setattr(manager, "_daemon_lock", interleave)
    with pytest.raises(ValueError, match="随应用提供"):
        manager.install_from_zip_bytes(_community_copy(id="alternate", replaces=[FILES]))
    assert intervened and manager.get_plugin(FILES)["enabled"]


def test_installed_community_and_reviewed_bundle_can_still_update(manager, files):
    manager.install_from_zip_bytes(_community_copy())
    manager.set_enabled(FILES, False)
    updated = manager.install_from_zip_bytes(_community_copy(version="9.1"))
    assert updated["version"] == "9.1" and not updated["enabled"]
    manager.uninstall_plugin(FILES)
    bundles.connect_bundled(manager, FILES, _config(files))
    config = _config_path(manager).read_bytes()
    manager.set_enabled(FILES, False)
    origin = manager.get_plugin(FILES)["origin"]
    with pytest.raises(ValueError, match="随应用提供"):
        manager.install_from_zip_bytes(_community_copy(version=origin.split(":")[1]), origin=origin)
    raw, digest = bundles._archive("filesystem", bundles._lock())
    reviewed = manager.install_from_zip_bytes(raw, origin=origin, expected_sha256=digest)
    assert reviewed["origin"] == origin and not reviewed["enabled"]
    assert _config_path(manager).read_bytes() == config


def test_disabled_and_restricted_modules_are_not_reenabled(manager, files):
    set_builtin_module_config(manager.root, "notes.obsidian", enabled=False)
    with pytest.raises(bundles.BundleError, match="module_disabled"):
        bundles.connect_bundled(manager, scope.PREFIX + "obsidian", {"vault_paths": [str(files)]})
    manager.plugins_dir.mkdir(parents=True, exist_ok=True)
    manager.state_path.write_text(json.dumps({"privacy_overrides": {FILES: "local_only"}}))
    with pytest.raises(bundles.BundleError, match="connector_unavailable"):
        bundles.connect_bundled(manager, FILES, _config(files))
    assert not _config_path(manager).exists()


def test_tampering_fails_before_activation(manager, files, monkeypatch):
    copy = files / "assets"
    shutil.copytree(bundles.ASSETS, copy)
    monkeypatch.setattr(bundles, "ASSETS", copy)
    (copy / "filesystem.py.txt").write_text("raise SystemExit(1)")
    with pytest.raises(bundles.BundleError, match="bundle_invalid"):
        bundles.connect_bundled(manager, FILES, _config(files))
    assert not manager.root.exists()


def test_partial_install_does_not_leave_settings_behind(manager, files, monkeypatch):
    def fail(*args, **kwargs):
        assert _config_path(manager).is_file()
        raise OSError("synthetic error")

    monkeypatch.setattr(manager, "install_from_zip_bytes", fail)
    with pytest.raises(OSError):
        bundles.connect_bundled(manager, FILES, _config(files))
    assert not _config_path(manager).exists()


def test_parallel_connect_never_replaces_another_scope(manager, files):
    def try_connect(option):
        try:
            bundles.connect_bundled(
                manager, FILES, {**_config(files), "extract_text_preview": option}
            )
            return option
        except bundles.BundleError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(try_connect, [False, True]))
    assert results.count("already_installed") == 1
    winner = next(option for option in results if type(option) is bool)
    assert json.loads(_config_path(manager).read_text())["extract_text_preview"] is winner


@pytest.mark.skipif(sys.platform not in {"linux", "darwin"}, reason="Unix driver process")
def test_real_driver_respects_scope_delivery_and_withdrawal(manager, files):
    marker = "CobaltSycamore"
    hidden = "ExcludedHickory"
    (files / f"{marker}.md").write_text("Synthetic content for a project.")
    private = files / "Private"
    private.mkdir()
    (private / f"{hidden}.md").write_text("Synthetic excluded document.")
    (files / f"{hidden}.md").symlink_to(private / f"{hidden}.md")
    bundles.connect_bundled(manager, FILES, {**_config(files), "exclude_folders": ["Private"]})
    server = _SandboxIngestServer(manager.root)
    server.start()
    try:

        def sync():
            return manager.run_action(FILES, "sync", workbench_url=server.base_url)

        first = sync()
        assert first["ok"] and first["created"] == 1
        assert sync()["ingest"]["submitted"] == 0
        assert len(server.ingested_events) == 1
        assert hidden not in str(server.ingested_events)
        assert "Synthetic content" not in str(server.ingested_events)
        assert server.ingested_events[0]["privacy"]["device_bound"] is True
        store = server.store
        rows = store.list_raw(sources=["files.local"], agent=True)
        assert len(rows) == 1 and marker in str(rows[0])
        raw_id = rows[0]["id"]
        payload, err, _, _ = _execute_cloud_tool(
            store.data_dir,
            {"label": "test", "scopes": ["memories:read"]},
            "expand_evidence",
            {"id": raw_id},
        )
        assert err and marker not in str(payload)
        out = manager.root.parent / "mobile"
        export_mobile_snapshot(store, out)
        assert all(marker.encode() not in f.read_bytes() for f in out.rglob("*") if f.is_file())
        store.delete_raw(raw_id)
        assert not store.list_raw(sources=["files.local"], agent=True)
        (files / "new.md").write_text("New synthetic document")
        # Simulate an edit outside Workbench. The driver must also fail closed.
        _config_path(manager).write_text('{"watch_paths":[]}')
        result = sync()
        assert not result["ok"] and "privacy_review_required" in str(result)
        assert len(server.ingested_events) == 1
    finally:
        server.stop()


@pytest.mark.skipif(sys.platform not in {"linux", "darwin"}, reason="Unix fake CLI")
def test_lark_live_paths_only_request_allowed_calendars_and_chat_messages(manager, monkeypatch):
    # No real account or CLI. No fixture mode. Only the local fake binary is on PATH.
    home = manager.root.parent
    cli = home / "lark-cli"
    cli.write_text(
        """#!/bin/sh
printf '%s\\n' "$*" >> "$HOME/calls.txt"
case "$1 $2" in
    "auth status") printf '%s' '{"identities":{"user":{"available":true,"openId":"ou_local"}}}' ;;
    "im +chat-list") printf '%s' '{"items":[{"chat_id":"oc_included"},{"chat_id":"oc_excluded"},{"chat_id":"oc_other"}]}' ;;
    *) printf '%s' '{"items":[]}' ;;
esac
"""
    )
    cli.chmod(0o700)
    monkeypatch.setenv("PATH", str(home))
    cal = scope.PREFIX + "lark-calendar"
    im = scope.PREFIX + "lark-im"
    bundles.connect_bundled(manager, cal, {"calendar_ids": ["chosen"]})
    bundles.connect_bundled(
        manager,
        im,
        {"allow_chat_ids": ["oc_included", "oc_excluded"], "exclude_chat_ids": ["oc_excluded"]},
    )
    assert not (home / "calls.txt").exists()
    server = _SandboxIngestServer(manager.root)
    server.start()
    try:
        for pid in [cal, im]:
            assert manager.run_action(pid, "sync", workbench_url=server.base_url)["ok"]
    finally:
        server.stop()
    log = (home / "calls.txt").read_text().splitlines()
    agenda = [s for s in log if s.startswith("calendar +agenda")]
    chat = [s for s in log if s.startswith("im +chat-messages-list")]
    assert len(agenda) == 1 and "--calendar-id chosen" in agenda[0]
    assert len(chat) == 1 and "--chat-id oc_included" in chat[0]
    assert len(log) == 4
    assert "oc_excluded" not in str(log) and "oc_other" not in str(log)


def _scope_changes(slug, files):
    if slug == "things" and sys.platform != "darwin":
        pytest.skip("Things uses macOS automation")
    kept = files / "设计 评审，第一期"
    removed = files / "未选择📁"
    for path in (kept, removed):
        (path / ".git").mkdir(parents=True)
    folder = {
        "obsidian": "vault_paths",
        "filesystem": "watch_paths",
        "git-local": "repo_paths",
        "linear": "export_dirs",
        "mail": "mail_dirs",
        "apple-calendar": "ics_dirs",
        "releases": "manifest_dirs",
    }
    if slug in folder:
        k = folder[slug]
        initial = {k: [str(kept), str(removed)]}
        if slug == "apple-calendar":
            initial["use_apple_calendar_jxa"] = False
        if slug == "linear":
            initial["auth_mode"] = "export_only"
        return initial, {k: [str(kept)]}, {k: []}
    return {
        "github": ({"sync_commits": True}, {"sync_commits": False}, {"repos": ["/"]}),
        "things": (
            {"include_completed": True},
            {"include_completed": False},
            {"include_completed": 1},
        ),
        "lark-im": (
            {"allow_chat_ids": ["oc_A", "oc_B"]},
            {"exclude_chat_ids": ["oc_B"]},
            {"allow_chat_ids": []},
        ),
        "lark-docs": (
            {"fetch_doc_body": True},
            {"fetch_doc_body": False},
            {"wiki_space_ids": ["*"]},
        ),
        "lark-calendar": (
            {"calendar_ids": ["first", "other"]},
            {"calendar_ids": ["first"]},
            {"sync_calendar": False},
        ),
        "lark-meetings": (
            {"include_minutes": True},
            {"include_minutes": False},
            {"include_transcript": True},
        ),
    }[slug]


def _runtime(manager, pid):
    manifest = manager._load_manifest(manager.plugins_dir / pid)

    class Runtime:
        data_dir = manager.root
        plugin_id = pid
        source_namespace = manifest.source_namespace
        config_path = manager.resolve_config_path(manifest)

        def ensure_active(self):
            pass

    def read_regular(path):
        return path.read_bytes() if path.exists() else None

    return scope.guarded_runtime(Runtime, read_regular, PermissionError)()


@pytest.mark.parametrize("slug", list(scope.FIELDS))
def test_narrowing_scope_invalidates_in_flight_actions(slug, manager, files):
    initial, narrower, invalid = _scope_changes(slug, files)
    pid = scope.PREFIX + slug
    bundles.connect_bundled(manager, pid, initial)
    in_flight = _runtime(manager, pid)
    in_flight.ensure_active()
    saved = manager.save_config(pid, narrower)
    assert all(saved[k] == v for k, v in narrower.items())
    with pytest.raises(PermissionError, match="privacy_review_required"):
        in_flight.ensure_active()
    replacement = _runtime(manager, pid)
    replacement.ensure_active()
    original = replacement.config_path.read_bytes()
    with pytest.raises(scope.ScopeError):
        manager.save_config(pid, invalid)
    assert replacement.config_path.read_bytes() == original
    replacement.ensure_active()
    with pytest.raises(scope.ScopeError):
        scope.normalize_scope(slug, {**saved, **invalid}, manager.root)
    manager.set_enabled(pid, False)
    with pytest.raises(PermissionError, match="privacy_review_required"):
        replacement.ensure_active()


def test_in_flight_action_rechecks_selected_path_on_disk(manager, files):
    selected = files / "selected"
    selected.mkdir()
    bundles.connect_bundled(manager, FILES, _config(selected))
    action = _runtime(manager, FILES)
    action.ensure_active()
    previous = files.rename(files.with_name("moved"))
    files.symlink_to(previous, target_is_directory=True)
    with pytest.raises(PermissionError, match="privacy_review_required"):
        action.ensure_active()


def test_in_flight_action_rechecks_builtin_permission(manager, files):
    pid = scope.PREFIX + "obsidian"
    bundles.connect_bundled(manager, pid, {"vault_paths": [str(files)]})
    action = _runtime(manager, pid)
    action.ensure_active()
    set_builtin_module_config(manager.root, "notes.obsidian", enabled=False)
    with pytest.raises(PermissionError, match="privacy_review_required"):
        action.ensure_active()


def test_explicit_recovery_scopes_do_not_reinterpret_legacy_selection(manager, files):
    legacy = {"sync_prs": True, "sync_issues": True, "sync_stars": False,
              "sync_commits": True, "repos": ["Sample/CI"]}
    assert scope.normalize_scope("github", legacy, manager.root) == legacy
    assert scope.runtime_options("github", legacy, {"commit_repos": ["unapproved/all"]})["commit_repos"] == []
    for bad in (["../all"], ["Sample/Other.git"], ["owner/r?arg=x"], [f"r/{i}" for i in range(9)]):
        with pytest.raises(scope.ScopeError):
            scope.normalize_scope("github", {"commit_repos": bad}, manager.root)
    selected = files / "Selected"
    extra = files / "Unselected"
    selected.mkdir()
    extra.mkdir()
    obsidian = {"vault_paths": [str(selected)], "exclude_folders": []}
    assert scope.normalize_scope("obsidian", obsidian, manager.root) == obsidian
    assert scope.runtime_options("obsidian", obsidian, {"download_vault_paths": [str(selected)]})["download_vault_paths"] == []
    pid = scope.PREFIX + "obsidian"
    bundles.connect_bundled(manager, pid, obsidian)
    with pytest.raises(scope.ScopeError):
        manager.save_config(pid, {"download_vault_paths": [str(extra)]})
    manager.save_config(pid, {"download_vault_paths": [str(selected)]})
    flight = _runtime(manager, pid)
    flight.ensure_active()
    manager.save_config(pid, {"download_vault_paths": []})
    with pytest.raises(PermissionError, match="privacy_review_required"):
        flight.ensure_active()


def test_cloud_vault_under_library_needs_a_specific_folder_and_local_marker(manager, monkeypatch):
    home = manager.root.parent / "home"
    monkeypatch.setenv("HOME", str(home))
    parent = home / "Library" / "Mobile Documents" / "iCloud~md~obsidian" / "Documents"
    vault = parent / "Chosen"
    vault.mkdir(parents=True)
    for path in (home / "Library", parent, vault):
        with pytest.raises(scope.ScopeError):
            scope.normalize_scope("obsidian", {"vault_paths": [str(path)]}, manager.root)
    (vault / ".obsidian").mkdir()
    result = scope.normalize_scope("obsidian", {"vault_paths": [str(vault)]}, manager.root)
    assert result["vault_paths"] == [str(vault.resolve())]
    with pytest.raises(scope.ScopeError):
        scope.normalize_scope("filesystem", {"watch_paths": [str(vault)]}, manager.root)
