"""Offline release checks, isolated from the host keychain and network."""

import importlib
import json
import os
import plistlib
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "native/RawMemoryApp/scripts"
ENTITLEMENTS_PLIST = SCRIPTS.parent / "RawMemoryApp.entitlements"
TAG = "v0.5.0-beta.9"
FINGERPRINT = "A" * 40
TEAM = "TESTTEAM01"


@pytest.fixture
def release(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    mod = importlib.import_module("release_standalone")
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("RM_ASC_KEY_ID", raising=False)
    monkeypatch.delenv("RM_ASC_ISSUER", raising=False)
    monkeypatch.setenv("RM_ORG_CERT_SHA1", FINGERPRINT)
    monkeypatch.setenv("RM_ORG_TEAM_ID", TEAM)
    monkeypatch.setenv("RM_NOTARY_PROFILE", "test-only")
    monkeypatch.setattr(mod, "run", lambda *args, **kw: pytest.fail("Unexpected external tool"))
    return mod


@pytest.mark.parametrize("tag", ["v0.5.0-beta.8", "v0.4.9", "v0.5.0-beta.08", "v0.5.0-beta.9/foo"])
def test_no_relabeling_preview_or_old_assets(release, tag):
    with pytest.raises(RuntimeError):
        release.check_release(tag)


def test_candidate_versions_match_checkout(release, monkeypatch):
    monkeypatch.setattr(release, "ROOT", SCRIPTS.parents[2])
    calls = []
    monkeypatch.setattr(release, "run", lambda *args: calls.append(args))
    release.check_release(release.version())
    assert calls == [("uv", "lock", "--check", "--offline")]


def test_preflight_filters_identities_and_redacts_all_cert_details(release, monkeypatch, capsys):
    output = (
        f'  1) {FINGERPRINT} "Apple Development: sample ({TEAM})"\n'
        f'  2) {FINGERPRINT} "Developer ID Application: Test Organization ({TEAM})"\n'
    ).encode()
    monkeypatch.setattr(release, "run", lambda *a, **kw: SimpleNamespace(stdout=output))
    assert release.identities() == {(FINGERPRINT, TEAM)}
    assert release.doctor("v0.5.0-beta.8") == 2
    report = capsys.readouterr().out
    assert "Test Organization" not in report and TEAM not in report and FINGERPRINT not in report
    result = json.loads(report)
    assert result["approved_identity_present"] and not result["new_version_aligned"]


def test_missing_signer_never_selects_another_identity(release, monkeypatch):
    monkeypatch.setattr(release, "identities", lambda: {("B" * 40, TEAM)})
    with pytest.raises(RuntimeError, match="unavailable"):
        release.prepare(release.ROOT / "test.dmg", TAG)


def test_nested_code_rejects_outside_links(release, tmp_path):
    app = tmp_path / release.APP
    runtime = app / "Contents/Resources/runtime"
    binary = app / "Contents/MacOS/RawMemoryApp"
    binary.parent.mkdir(parents=True)
    binary.touch()
    fixtures = [
        runtime / filename
        for filename in (
            "bin/python3.12",
            "lib/libpython3.12.dylib",
            "lib/module.so",
            "extension_without_suffix",
        )
    ]
    for item in fixtures:
        item.parent.mkdir(parents=True, exist_ok=True)
        item.write_bytes(bytes.fromhex("cffaedfe"))
    (runtime / ".raw-memory-bundled").touch()
    assert release.nested_code(app) == sorted(fixtures)
    (runtime / "unexpected").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(RuntimeError, match="symlink"):
        release.nested_code(app)


def test_inner_signatures_have_timestamp_hardened_runtime_and_no_deep(release, monkeypatch):
    calls = []
    monkeypatch.setattr(release, "run", lambda *a: calls.append(a))
    release.sign("fixture.so")
    release.sign("fixture.app", entitlements=ENTITLEMENTS_PLIST)
    release.sign("fixture.dmg", image=True)
    assert all("--timestamp" in cmd and "--deep" not in cmd and FINGERPRINT in cmd for cmd in calls)
    assert ["runtime" in cmd for cmd in calls] == [True, True, False]
    assert ["--entitlements" in cmd for cmd in calls] == [False, True, False]
    app_cmd = calls[1]
    assert app_cmd[app_cmd.index("--entitlements") + 1] == ENTITLEMENTS_PLIST


def test_entitlements_rejected_on_nested_binaries_and_dmg(release, monkeypatch):
    monkeypatch.setattr(release, "run", lambda *a: pytest.fail("codesign must not be invoked"))
    with pytest.raises(RuntimeError, match="top-level .app"):
        release.sign("libpython3.12.dylib", entitlements=ENTITLEMENTS_PLIST)
    with pytest.raises(RuntimeError, match="top-level .app"):
        release.sign("module.so", entitlements=ENTITLEMENTS_PLIST)
    with pytest.raises(RuntimeError, match="top-level .app"):
        release.sign("fixture.dmg", image=True, entitlements=ENTITLEMENTS_PLIST)


def test_prepare_passes_entitlements_only_on_top_level_app(release, tmp_path, monkeypatch):
    monkeypatch.setattr(release, "identities", lambda: {(FINGERPRINT, TEAM)})
    monkeypatch.setattr(release, "verify_app", lambda *a: None)
    dmg = tmp_path / f"RawMemory-Standalone-{TAG}-darwin-arm64.dmg"
    codesign_calls = []

    def fake_run(*cmd, **kw):
        tool = Path(cmd[0]).name
        if tool == "git":
            return SimpleNamespace(stdout=b"", stderr=b"", returncode=0)
        if tool == "bash":
            out_arg = next(str(a) for a in cmd if str(a).startswith("--out-dir="))
            out_dir = Path(out_arg.split("=", 1)[1])
            preview = out_dir / "standalone/Raw Memory Preview.app"
            (preview / "Contents/MacOS").mkdir(parents=True)
            (preview / "Contents/MacOS/RawMemoryApp").write_bytes(bytes.fromhex("cffaedfe"))
            runtime = preview / "Contents/Resources/runtime"
            (runtime / "bin").mkdir(parents=True)
            (runtime / "lib").mkdir(parents=True)
            (runtime / ".raw-memory-bundled").write_text("1\n")
            for rel in ("bin/python3.12", "lib/libpython3.12.dylib", "lib/ext.so"):
                (runtime / rel).write_bytes(bytes.fromhex("cffaedfe"))
            meta = (
                runtime
                / "lib/python3.12/site-packages/context_instrumentality-0.5.0b9.dist-info/METADATA"
            )
            meta.parent.mkdir(parents=True)
            meta.write_text("Name: context-instrumentality\nVersion: 0.5.0b9\n")
            (preview / "Contents/Info.plist").write_bytes(
                plistlib.dumps(
                    dict(
                        CFBundleIdentifier="app.rawmemory.desktop.preview",
                        RawMemoryEmbeddedEngine=True,
                        CFBundleShortVersionString="0.5.0",
                        CFBundleVersion="5009",
                    )
                )
            )
            return SimpleNamespace(stdout=b"", stderr=b"", returncode=0)
        if tool == "codesign":
            codesign_calls.append(cmd)
            return SimpleNamespace(stdout=b"", stderr=b"", returncode=0)
        if tool == "hdiutil" and cmd[1] == "create":
            Path(cmd[-1]).write_bytes(b"fake-dmg")
            return SimpleNamespace(stdout=b"", stderr=b"", returncode=0)
        pytest.fail(f"Unexpected command {cmd}")

    monkeypatch.setattr(release, "run", fake_run)
    monkeypatch.setattr(release, "verify_signature", lambda *a, **kw: None)
    release.prepare(dmg, TAG)

    assert dmg.is_file()
    nested_cmds = [c for c in codesign_calls if Path(c[-1]).suffix in {".dylib", ".so"} or Path(c[-1]).name == "python3.12"]
    app_cmds = [c for c in codesign_calls if Path(c[-1]).suffix == ".app"]
    dmg_cmds = [c for c in codesign_calls if Path(c[-1]).suffix == ".dmg"]
    assert len(nested_cmds) == 3
    assert all("--entitlements" not in c and "--options" in c and "--deep" not in c for c in nested_cmds)
    assert len(app_cmds) == 1
    assert "--entitlements" in app_cmds[0]
    assert app_cmds[0][app_cmds[0].index("--entitlements") + 1] == release.ENTITLEMENTS
    assert "--deep" not in app_cmds[0]
    assert len(dmg_cmds) == 1
    assert "--entitlements" not in dmg_cmds[0]


@pytest.mark.parametrize(
    "payload,should_pass",
    [
        (
            {
                "com.apple.security.personal-information.calendars": True,
                "com.apple.security.automation.apple-events": True,
            },
            True,
        ),
        ({"com.apple.security.personal-information.calendars": True}, False),
        ({"com.apple.security.automation.apple-events": True}, False),
        (
            {
                "com.apple.security.personal-information.calendars": True,
                "com.apple.security.automation.apple-events": False,
            },
            False,
        ),
        ({}, False),
        (None, False),
    ],
)
def test_verify_app_checks_both_required_entitlements(release, tmp_path, monkeypatch, payload, should_pass):
    app = tmp_path / release.APP
    (app / "Contents/MacOS").mkdir(parents=True)
    (app / "Contents/MacOS/RawMemoryApp").touch()
    runtime = app / "Contents/Resources/runtime"
    (runtime / "bin").mkdir(parents=True)
    (runtime / "lib").mkdir(parents=True)
    (runtime / ".raw-memory-bundled").write_text("1\n")
    (runtime / "bin/python3.12").write_bytes(bytes.fromhex("cffaedfe"))
    (runtime / "lib/libpython3.12.dylib").write_bytes(bytes.fromhex("cffaedfe"))
    meta = runtime / "lib/python3.12/site-packages/context_instrumentality-0.5.0b9.dist-info/METADATA"
    meta.parent.mkdir(parents=True)
    meta.write_text("Name: context-instrumentality\nVersion: 0.5.0b9\n")
    (app / "Contents/Info.plist").write_bytes(
        plistlib.dumps(
            dict(
                CFBundleIdentifier=release.BUNDLE_ID,
                RawMemoryEmbeddedEngine=True,
                RawMemoryRelease=TAG,
                CFBundleShortVersionString="0.5.0",
                CFBundleVersion="5009",
            )
        )
    )

    monkeypatch.setattr(release, "verify_signature", lambda *a, **kw: None)
    entitlement_checks = []

    def fake_run(*cmd, **kw):
        if Path(cmd[0]).name == "codesign" and "--entitlements" in cmd:
            entitlement_checks.append(cmd)
            raw = b"" if payload is None else plistlib.dumps(payload)
            return SimpleNamespace(stdout=raw, stderr=b"", returncode=0)
        return SimpleNamespace(stdout=b"", stderr=b"", returncode=0)

    monkeypatch.setattr(release, "run", fake_run)
    if should_pass:
        release.verify_app(app, TAG)
        assert len(entitlement_checks) == 1
    else:
        with pytest.raises(RuntimeError, match="entitlements"):
            release.verify_app(app, TAG)
        assert len(entitlement_checks) == 1


def test_build_app_sh_preserves_entitlements_in_both_standard_and_standalone_modes():
    script = (SCRIPTS / "build_app.sh").read_text(encoding="utf-8")
    assert 'ENTITLEMENTS_PATH="${APP_SRC_DIR}/RawMemoryApp.entitlements"' in script
    assert 'codesign --force --entitlements "${ENTITLEMENTS_PATH}" --sign - "${APP_BUNDLE}"' in script
    assert 'codesign --force --deep --options runtime --entitlements "${ENTITLEMENTS_PATH}" --sign "${IDENTITY}" "${APP_BUNDLE}"' in script
    assert 'codesign --force --deep --entitlements "${ENTITLEMENTS_PATH}" --sign - "${APP_BUNDLE}"' in script
    assert "com.apple.security.personal-information.calendars" in script
    assert "com.apple.security.automation.apple-events" in script


@pytest.mark.parametrize("omit", ["TeamIdentifier", "Authority", "Timestamp", "flags"])
def test_signature_check_rejects_partial_metadata(release, monkeypatch, omit):
    lines = [
        "flags=0x10000(runtime)",
        f"TeamIdentifier={TEAM}",
        "Authority=Developer ID Application: Test Organization",
        "Timestamp=1",
    ]

    def run(*cmd):
        if "--verify" in cmd:
            assert "--strict" in cmd and FINGERPRINT in " ".join(cmd)
        return SimpleNamespace(stderr=("\n" + "\n".join(lines)).encode())

    monkeypatch.setattr(release, "run", run)
    release.verify_signature("fixture.app")
    lines[:] = [line for line in lines if not line.startswith(omit)]
    with pytest.raises(RuntimeError):
        release.verify_signature("fixture.app")


@pytest.mark.parametrize("accepted", [True, False])
def test_staple_only_after_acceptance(release, monkeypatch, accepted):
    monkeypatch.setattr(release, "verify_signature", lambda *a, **kw: None)
    calls = []

    def run(*cmd, **kw):
        calls.append(cmd)
        status = "Accepted" if accepted else "Invalid"
        return SimpleNamespace(
            stdout=json.dumps({"id": "00000000-0000-0000-0000-000000000001", "status": status})
        )

    monkeypatch.setattr(release, "run", run)
    dmg = release.ROOT / "fixture.dmg"
    dmg.write_bytes(b"local fixture")
    for _ in range(2):
        if accepted:
            release.notarize(dmg)
        else:
            with pytest.raises(RuntimeError):
                release.notarize(dmg)
    assert "--keychain-profile" in calls[0] and "--no-wait" in calls[0]
    assert sum("submit" in call for call in calls) == 1
    assert sum("wait" in call for call in calls) == 2
    assert any("staple" in call for call in calls) == accepted
    dmg.write_bytes(b"changed")
    with pytest.raises(RuntimeError, match="Changed candidate"):
        release.notarize(dmg)


def test_bundle_must_contain_matching_engine_and_native_version(release, tmp_path):
    app = tmp_path / release.APP
    info = app / "Contents/Info.plist"
    metadata = (
        app
        / "Contents/Resources/runtime/lib/python3.12/site-packages/context_instrumentality-test.dist-info/METADATA"
    )
    metadata.parent.mkdir(parents=True)
    metadata.write_text("Name: context-instrumentality\nVersion: 0.5.0b9\n")
    values = dict(
        CFBundleIdentifier=release.BUNDLE_ID,
        RawMemoryEmbeddedEngine=True,
        RawMemoryRelease=TAG,
        CFBundleShortVersionString="0.5.0",
        CFBundleVersion="5009",
    )
    info.write_bytes(plistlib.dumps(values))
    release.check_bundle(app, TAG)
    for changes in (
        dict(CFBundleVersion="5008"),
        dict(CFBundleVersion="5010"),
        dict(CFBundleShortVersionString="0.4.0"),
        dict(RawMemoryEmbeddedEngine=False),
        dict(CFBundleIdentifier="app.rawmemory.desktop.preview"),
    ):
        info.write_bytes(plistlib.dumps({**values, **changes}))
        with pytest.raises(RuntimeError):
            release.check_bundle(app, TAG)
    info.write_bytes(plistlib.dumps(values))
    metadata.write_text("Name: context-instrumentality\nVersion: 0.5.0b8\n")
    with pytest.raises(RuntimeError, match="Stale"):
        release.check_bundle(app, TAG)


@pytest.mark.parametrize("bundle,protocol", [
    ("app.rawmemory.desktop.preview", None),
    ("app.rawmemory.desktop.standalone", 2),
    ("app.rawmemory.desktop", 1),
])
def test_unknown_native_protocol_never_falls_through_to_gui(release, tmp_path, monkeypatch, bundle, protocol):
    verifier = importlib.import_module("verify_standalone")
    app = tmp_path / release.APP
    (app / "Contents").mkdir(parents=True)
    info = {"CFBundleIdentifier": bundle, "RawMemoryEmbeddedEngine": True}
    if protocol is not None:
        info["RawMemoryInstallationCheck"] = protocol
    (app / "Contents/Info.plist").write_bytes(plistlib.dumps(info))
    monkeypatch.setattr(
        verifier.subprocess, "run", lambda *a, **kw: pytest.fail("An incompatible app must never launch")
    )
    with pytest.raises(RuntimeError, match="isolated native"):
        verifier.check_native(app)


def test_receipt_requires_byte_identical_public_asset(release, tmp_path, monkeypatch):
    asset = tmp_path / f"RawMemory-Standalone-{TAG}-darwin-arm64.dmg"
    asset.write_bytes(b"test fixture")
    content = asset.read_bytes()

    def run(*cmd):
        assert (
            cmd[-1]
            == f"https://github.com/rawmemory/raw-memory/releases/download/{TAG}/{asset.name}"
        )
        assert "--proto-redir" in cmd and "--proto" in cmd
        Path(cmd[cmd.index("--output") + 1]).write_bytes(content)

    monkeypatch.setattr(release, "run", run)
    record = release.receipt(asset, TAG)
    assert set(record) == {"schema", "asset", "release", "bytes", "sha256", "checks", "approved"}
    assert record["approved"] and record["sha256"] == release.sha256(asset)
    content = b"X" * len(content)
    with pytest.raises(RuntimeError, match="mismatch"):
        release.receipt(asset, TAG)


def test_no_side_effect_without_approval_or_failed_gate(release, tmp_path, monkeypatch):
    monkeypatch.setattr(release.sys, "platform", "darwin")
    monkeypatch.setattr(release.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(release, "version", lambda: TAG)
    monkeypatch.setattr(release, "check_release", lambda tag: None)
    folder = tmp_path / "dist/private-standalone" / TAG
    folder.mkdir(parents=True)
    dmg = folder / f"RawMemory-Standalone-{TAG}-darwin-arm64.dmg"
    dmg.write_bytes(b"preserve")
    with pytest.raises(RuntimeError, match="preserved"):
        release.main(["sign"])
    with pytest.raises(RuntimeError, match="submit-to-apple"):
        release.main(["notarize"])
    with pytest.raises(RuntimeError, match="submit-to-apple"):
        release.main(["finalize"])
    assert not (folder / "final").exists()
    with pytest.raises(RuntimeError, match="approve-download"):
        release.main(["site-receipt"])

    def reject(*a, **kw):
        raise RuntimeError("Gatekeeper rejected")

    monkeypatch.setattr(release, "verify_image", reject)
    with pytest.raises(RuntimeError, match="Gatekeeper"):
        release.main(["site-receipt", "--approve-download"])
    assert not (folder / "standalone-release.json").exists()
    assert dmg.read_bytes() == b"preserve"


@pytest.fixture
def images(release, monkeypatch):
    """Exercise the two DMG passes using only synthetic files and stubbed Apple tools."""
    monkeypatch.setattr(release.sys, "platform", "darwin")
    monkeypatch.setattr(release.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(release, "version", lambda: TAG)
    monkeypatch.setattr(release, "check_release", lambda tag: None)
    monkeypatch.setattr(release, "identities", lambda: {(FINGERPRINT, TEAM)})
    monkeypatch.setattr(release, "verify_signature", lambda *a, **kw: None)
    monkeypatch.setattr(release, "verify_app", lambda *a: None)
    monkeypatch.setattr(release, "check_engine", lambda *a: None)
    folder = release.ROOT / "dist/private-standalone" / TAG
    folder.mkdir(parents=True)
    source = folder / f"RawMemory-Standalone-{TAG}-darwin-arm64.dmg"
    source.write_text("original")
    final = folder / "final" / source.name
    calls = []
    binary = "Contents/MacOS/RawMemoryApp"
    ticket = "Contents/CodeResources"

    def run(*cmd, ok=(0,), **kw):
        calls.append(cmd)
        tool, action, path = Path(cmd[0]).name, cmd[1], cmd[-1]
        if tool == "hdiutil" and action == "attach":
            assert "-readonly" in cmd
            mount = cmd[-2]
            (mount / "Applications").symlink_to("/Applications")
            app = mount / release.APP
            (app / binary).parent.mkdir(parents=True)
            (app / binary).write_text(path.read_text().split()[0])
            if "inner" in path.read_text():
                (app / ticket).touch()
        elif tool == "ditto":
            shutil.copytree(cmd[1], path)
        elif tool == "hdiutil" and action == "create":
            app = cmd[cmd.index("-srcfolder") + 1] / release.APP
            assert (app / ticket).is_file()
            path.write_text((app / binary).read_text() + " inner")
        elif tool == "codesign":
            assert path.suffix == ".dmg"
        elif action == "stapler":
            if cmd[2] == "validate":
                valid = (path / ticket).is_file() if path.is_dir() else "outer" in path.read_text()
                if not valid:
                    code = os.EX_DATAERR if path.is_dir() else os.EX_NOINPUT
                    release.check(code in ok, "Missing ticket")
                    return SimpleNamespace(returncode=code)
            elif path.is_dir():
                (path / ticket).touch()
            else:
                path.write_text(path.read_text() + " outer")
        elif action == "notarytool":
            return SimpleNamespace(
                stdout=json.dumps(
                    {"id": "00000000-0000-0000-0000-000000000001", "status": "Accepted"}
                )
            )
        elif tool == "curl":
            Path(cmd[cmd.index("--output") + 1]).write_bytes(final.read_bytes())
        elif tool not in {"hdiutil", "spctl", "syspolicy_check"}:
            pytest.fail(f"Unexpected tool {tool}")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(release, "run", run)
    return source, final, calls


def test_two_explicit_uploads_preserve_first_image_and_publish_only_final(release, images):
    source, final, calls = images
    assert release.main(["notarize", "--submit-to-apple"]) == 0
    assert source.read_text() == "original outer" and not final.exists()
    first_record = source.with_suffix(".submission.json").read_bytes()
    for command in (["verify"], ["site-receipt", "--approve-download"]):
        with pytest.raises(RuntimeError, match="Missing ticket"):
            release.main(command)
    assert not any("curl" in cmd[0] for cmd in calls)
    assert not (source.parent / "standalone-release.json").exists()

    for _ in range(2):
        assert release.main(["finalize", "--submit-to-apple"]) == 0
    assert source.read_text() == "original outer" and final.read_text() == "original inner outer"
    assert source.with_suffix(".submission.json").read_bytes() == first_record
    assert final.with_suffix(".submission.json").exists()
    assert [cmd[3] for cmd in calls if "submit" in cmd] == [source, final]
    assert sum("create" in cmd for cmd in calls) == 1
    assert sum(cmd[0].endswith("codesign") for cmd in calls) == 1
    calls.clear()
    assert release.main(["verify"]) == 0
    assert any("distribution" in cmd for cmd in calls)
    # Read the source signature first. Only the verified final receives the distribution check.
    assert [cmd[-1] for cmd in calls if "attach" in cmd] == [source, final]
    assert sum("distribution" in cmd for cmd in calls) == 1
    assert release.main(["site-receipt", "--approve-download"]) == 0
    record = json.loads((final.parent / "standalone-release.json").read_text())
    assert record["sha256"] == release.sha256(final)


def test_fully_stapled_source_skips_repack_and_upload(release, images):
    source, final, calls = images
    source.write_text("original inner outer")
    assert release.main(["finalize", "--submit-to-apple"]) == 0
    assert not final.parent.exists()
    assert not any("notarytool" in cmd or "create" in cmd or "staple" in cmd for cmd in calls)


def test_finalization_requires_verified_outer_source(release, images):
    source, final, calls = images
    with pytest.raises(RuntimeError, match="Missing ticket"):
        release.main(["finalize", "--submit-to-apple"])
    assert source.read_text() == "original" and not final.parent.exists()
    assert not any("attach" in cmd or "notarytool" in cmd for cmd in calls)


@pytest.mark.parametrize("content", ["other inner", "original outer", "original inner"])
def test_finalization_never_overwrites_or_resubmits_conflicts(release, images, content):
    source, final, calls = images
    source.write_text("original outer")
    final.parent.mkdir()
    final.write_text(content)
    final.with_suffix(".submission.json").write_text('{"sha256":"stale"}')
    with pytest.raises(RuntimeError, match="original signed|Missing ticket|Changed candidate"):
        release.main(["finalize", "--submit-to-apple"])
    assert final.read_text() == content
    assert not any("notarytool" in cmd or "create" in cmd or "staple" in cmd for cmd in calls)


def test_final_directory_cannot_redirect_or_fall_back(release, images):
    source, final, calls = images
    source.write_text("original inner outer")
    final.parent.mkdir()
    with pytest.raises(RuntimeError, match="Missing private"):
        release.main(["verify"])
    final.symlink_to(source)
    with pytest.raises(RuntimeError, match="symlink"):
        release.main(["finalize", "--submit-to-apple"])
    assert not calls


def test_final_notary_timeout_resumes_record_without_repack(release, images, monkeypatch):
    source, final, calls = images
    source.write_text("original outer")
    run = release.run

    def timeout(*cmd, **kw):
        if "wait" in cmd:
            raise TimeoutError
        return run(*cmd, **kw)

    monkeypatch.setattr(release, "run", timeout)
    with pytest.raises(TimeoutError):
        release.main(["finalize", "--submit-to-apple"])
    assert final.read_text() == "original inner"
    monkeypatch.setattr(release, "run", run)
    assert release.main(["finalize", "--submit-to-apple"]) == 0
    assert final.read_text() == "original inner outer"
    assert sum("create" in cmd for cmd in calls) == 1
    assert sum("submit" in cmd for cmd in calls) == 1


@pytest.mark.parametrize("command", [["verify"], ["site-receipt", "--approve-download"]])
def test_new_process_rechecks_identity_before_executing_or_approving(release, images, command, monkeypatch):
    source, final, calls = images
    source.write_text("original outer")
    final.parent.mkdir()
    final.write_text("other inner outer")
    monkeypatch.setattr(release, "check_engine", lambda *args: pytest.fail("unverified application ran"))
    with pytest.raises(RuntimeError, match="original signed"):
        release.main(command)
    assert not any("curl" in cmd[0] or "submit" in cmd for cmd in calls)
    assert not (final.parent / "standalone-release.json").exists()


def test_distribution_failure_blocks_receipt_even_with_both_tickets(release, images, monkeypatch):
    source, final, calls = images
    source.write_text("original outer")
    final.parent.mkdir()
    final.write_text("original inner outer")
    run = release.run

    def reject(*cmd, **kw):
        if "distribution" in cmd:
            raise RuntimeError("Distribution failed")
        return run(*cmd, **kw)

    monkeypatch.setattr(release, "run", reject)
    with pytest.raises(RuntimeError, match="Distribution failed"):
        release.main(["site-receipt", "--approve-download"])
    assert not any("curl" in cmd[0] for cmd in calls)
    assert not list(source.parent.rglob("standalone-release.json"))
