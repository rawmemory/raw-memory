"""Offline tests for the release operator. All homes and credential references are synthetic."""

from __future__ import annotations

import importlib
import json
import os
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

_SCRIPTS = Path(__file__).resolve().parents[1] / "native/RawMemoryApp/scripts"
_KEY_ID = "TESTKEY001"
_ISSUER = "00000000-abcd-0000-0000-000000000001"
_JOB = "00000000-0000-0000-0000-000000000002"
_CERT = "B" * 40
_TEAM = "TESTTEAM01"
_TAG = "v0.5.0-beta.10"
_MARKER = "fixture-text-never-read"


@pytest.fixture
def release(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(_SCRIPTS))
    mod = importlib.import_module("release_standalone")
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setattr(mod.sys, "platform", "darwin")
    monkeypatch.setattr(mod.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(mod, "version", lambda: _TAG)
    monkeypatch.setattr(mod, "check_release", lambda _: None)
    monkeypatch.setattr(mod, "identities", lambda: {(_CERT, _TEAM)})
    monkeypatch.setenv("RM_ORG_CERT_SHA1", _CERT)
    monkeypatch.setenv("RM_ORG_TEAM_ID", _TEAM)
    monkeypatch.setenv("HOME", str(tmp_path))
    for key in ("RM_NOTARY_PROFILE", "RM_ASC_KEY_ID", "RM_ASC_ISSUER"):
        monkeypatch.delenv(key, raising=False)

    def denied(*args, **kwargs):
        pytest.fail("Unexpected host command")

    monkeypatch.setattr(subprocess, "run", denied)
    return mod


@pytest.fixture
def key(release, monkeypatch):
    monkeypatch.setenv("RM_ASC_KEY_ID", _KEY_ID)
    monkeypatch.setenv("RM_ASC_ISSUER", _ISSUER)
    path = release.ROOT / ".appstoreconnect" / "private_keys" / f"AuthKey_{_KEY_ID}.p8"
    path.parent.mkdir(parents=True, mode=0o700)
    path.write_text(_MARKER)
    path.chmod(0o600)
    return path


def _private(output, root):
    for value in (_KEY_ID, _ISSUER, str(root), _MARKER, _TEAM, _CERT, "AuthKey_", ".p8", "fixture-profile"):
        assert value not in output


@pytest.mark.parametrize("mode", ["profile", "team", "mixed", "missing"])
def test_doctor_reports_only_readiness(release, key, monkeypatch, capsys, mode):
    if mode in ("profile", "mixed"):
        monkeypatch.setenv("RM_NOTARY_PROFILE", "fixture-profile")
    if mode in ("profile", "missing"):
        monkeypatch.delenv("RM_ASC_KEY_ID")
        monkeypatch.delenv("RM_ASC_ISSUER")
    calls = []
    monkeypatch.setattr(release, "run", lambda *cmd, **kw: calls.append(cmd))
    expected = mode in ("profile", "team")
    assert release.doctor(_TAG) == (0 if expected else 2)
    output = capsys.readouterr().out
    _private(output, release.ROOT)
    report = json.loads(output)
    assert report["notary_profile_configured"] == (mode == "profile")
    assert report["notary_team_key_configured"] == (mode == "team")
    assert report["notary_credentials_configured"] == expected
    assert report["approved_identity_present"] and report["developer_id_application_count"] == 1
    assert all(cmd[:2] == ("/usr/bin/xcrun", "--find") for cmd in calls)


@pytest.mark.parametrize("mode", [0o400, 0o600])
def test_submission_and_resume_pass_only_standard_references_without_reading_the_key(release, key, monkeypatch, mode):
    key.chmod(mode)
    dmg = release.ROOT / "fixture.dmg"
    dmg.write_bytes(b"candidate")
    real_open, os_open = Path.open, os.open

    def guard(path, *args, **kwargs):
        if path == key:
            pytest.fail("Release script opened private material")
        return real_open(path, *args, **kwargs)

    def guard_fd(path, *args, **kwargs):
        if Path(path) == key:
            pytest.fail("Release script opened private material")
        return os_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guard)
    monkeypatch.setattr(os, "open", guard_fd)
    calls = []

    def run(*cmd, **kw):
        calls.append(cmd)
        return SimpleNamespace(stdout=json.dumps({"id": _JOB, "status": "Accepted"}))

    monkeypatch.setattr(release, "run", run)
    monkeypatch.setattr(release, "verify_signature", lambda *a, **kw: None)
    _private(repr(release.notary_auth()), release.ROOT)
    release.notarize(dmg)
    release.notarize(dmg)
    actions = [cmd for cmd in calls if "notarytool" in cmd]
    assert [cmd[2] for cmd in actions] == ["submit", "wait", "wait"]
    for cmd in actions:
        assert cmd[:2] == ("/usr/bin/xcrun", "notarytool")
        assert cmd[cmd.index("--key") + 1] == str(key)
        assert cmd[cmd.index("--key-id") + 1] == _KEY_ID
        assert cmd[cmd.index("--issuer") + 1] == _ISSUER
        assert "--keychain-profile" not in cmd and _MARKER not in str(cmd)
    record = dmg.with_suffix(".submission.json")
    assert stat.S_IMODE(record.stat().st_mode) == 0o600
    assert set(json.loads(record.read_text())) == {"id", "sha256"}
    _private(record.read_text(), release.ROOT)


@pytest.mark.parametrize("variable,value", [
    ("RM_NOTARY_PROFILE", "fixture-profile"), ("RM_NOTARY_PROFILE", ""),
    ("RM_ASC_KEY_ID", None), ("RM_ASC_ISSUER", None), ("RM_ASC_KEY_ID", ""),
    ("RM_ASC_KEY_ID", "A" * 9), ("RM_ASC_KEY_ID", "A" * 11), ("RM_ASC_KEY_ID", _KEY_ID.lower()),
    ("RM_ASC_KEY_ID", "../ABCDEFG"), ("RM_ASC_KEY_ID", "A/BCDEFGHI"), ("RM_ASC_KEY_ID", _KEY_ID + "\n"),
    ("RM_ASC_ISSUER", ""), ("RM_ASC_ISSUER", _ISSUER.replace("-", "")),
    ("RM_ASC_ISSUER", "{" + _ISSUER + "}"), ("RM_ASC_ISSUER", _ISSUER.upper()),
    ("RM_ASC_ISSUER", _ISSUER + "\n"), ("RM_ASC_ISSUER", "../../" + _MARKER),
])
def test_incomplete_or_mixed_settings_fail_before_path_lookup(release, key, monkeypatch, variable, value):
    if value is None:
        monkeypatch.delenv(variable)
    else:
        monkeypatch.setenv(variable, value)
    monkeypatch.setattr(Path, "home", lambda: pytest.fail("Unexpected key lookup"))
    with pytest.raises(RuntimeError) as error:
        release.notarize(release.ROOT / "missing.dmg")
    _private(str(error.value), release.ROOT)


@pytest.mark.parametrize("name", ["", " ", "-f", "--key", "fixture-profile\n", " bad", "foo\tbar"])
def test_profile_must_be_one_printable_nonoption(release, monkeypatch, name):
    monkeypatch.setenv("RM_NOTARY_PROFILE", name)
    with pytest.raises(RuntimeError) as error:
        release.notary_auth()
    _private(str(error.value), release.ROOT)


@pytest.mark.parametrize("case", [
    "symlink", "directory", "hardlink", "ancestor", "grandparent", "other_owner", "no_read",
    "group_read", "world_read", "world_writable_folder", "empty", "missing", "bad_home",
])
def test_unsafe_key_rejected_before_any_tool(release, key, monkeypatch, case):
    if case == "symlink":
        key.symlink_to(key.rename(key.with_suffix(".other")))
    elif case == "directory":
        key.unlink()
        key.mkdir(mode=0o700)
    elif case == "hardlink":
        os.link(key, key.with_suffix(".other"))
    elif case in ("ancestor", "grandparent"):
        directory = key.parent if case == "ancestor" else key.parent.parent
        directory.symlink_to(directory.rename(directory.with_suffix(".other")), target_is_directory=True)
    elif case == "other_owner":
        original = Path.lstat
        def other(path):
            info = original(path)
            if path == key:
                return SimpleNamespace(st_mode=info.st_mode, st_uid=info.st_uid + 1)
            return info
        monkeypatch.setattr(Path, "lstat", other)
    elif case == "world_writable_folder":
        key.parent.chmod(0o777)
    elif case == "empty":
        key.write_bytes(b"")
    elif case == "missing":
        key.unlink()
    elif case == "bad_home":
        monkeypatch.setenv("HOME", str(release.ROOT / "side" / ".."))
    else:
        key.chmod({"group_read": 0o640, "world_read": 0o604, "no_read": 0o200}[case])
    with pytest.raises(RuntimeError) as error:
        release.notarize(release.ROOT / "fixture.dmg")
    _private(str(error.value), release.ROOT)


@pytest.mark.parametrize("failure", ["changed", "timeout", "response", "wrong_job", "launch", "receipt"])
def test_no_ticket_or_sensitive_diagnostics_after_failed_verification(release, key, monkeypatch, failure):
    dmg = release.ROOT / "candidate.dmg"
    dmg.write_bytes(b"synthetic")
    if failure == "receipt":
        dmg.with_suffix(".submission.json").write_text(_MARKER)
    monkeypatch.setattr(release, "verify_signature", lambda *a, **kw: None)
    calls = []

    def run(*cmd, **kw):
        calls.append(cmd)
        assert cmd[1] == "notarytool", "No staple after failure"
        if failure == "timeout":
            raise subprocess.TimeoutExpired(cmd, 60, stderr=str(key))
        if failure == "launch":
            raise OSError(str(key))
        if failure == "response":
            return SimpleNamespace(stdout=_MARKER)
        if cmd[2] == "submit" and failure == "changed":
            key.unlink()
            key.write_text("other")
            key.chmod(0o600)
        job = _ISSUER if failure == "wrong_job" and cmd[2] == "wait" else _JOB
        return SimpleNamespace(stdout=json.dumps({"id": job, "status": "Accepted"}))

    monkeypatch.setattr(release, "run", run)
    with pytest.raises((RuntimeError, TimeoutError)) as error:
        release.notarize(dmg)
    _private(str(error.value), release.ROOT)
    if failure == "changed":
        assert [cmd[2] for cmd in calls] == ["submit"]


def test_real_runner_strips_credential_environment_and_command_exceptions(release, key, monkeypatch):
    def fake(cmd, **kwargs):
        assert not any(name.startswith(("RM_ASC_", "RM_NOTARY_", "RM_ORG_")) for name in kwargs["env"])
        raise subprocess.TimeoutExpired(cmd, 1, stderr=str(key))

    monkeypatch.setattr(subprocess, "run", fake)
    with pytest.raises(TimeoutError) as error:
        release.run("/usr/bin/xcrun", "notarytool", "wait", _JOB, *release.notary_auth().options)
    _private(str(error.value), release.ROOT)


@pytest.mark.parametrize("action", ["notarize", "finalize"])
def test_approval_must_be_explicit_and_pin_must_be_present(release, key, monkeypatch, capsys, action):
    folder = release.ROOT / "dist/private-standalone" / _TAG
    folder.mkdir(parents=True)
    (folder / f"RawMemory-Standalone-{_TAG}-darwin-arm64.dmg").write_bytes(b"fixture")
    with pytest.raises(RuntimeError, match="submit-to-apple"):
        release.main([action])
    for option in ("--submit", "--submit-to", "--" + _MARKER):
        with pytest.raises(SystemExit) as error:
            release.main([action, option])
        assert error.value.code == 2
    _private(capsys.readouterr().err, release.ROOT)
    monkeypatch.delenv("RM_ORG_TEAM_ID")
    with pytest.raises(RuntimeError, match="organization"):
        release.main([action, "--submit-to-apple"])
