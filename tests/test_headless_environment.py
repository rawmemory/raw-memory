"""Headless curation must not bootstrap unrelated personal plugin processes."""
import os
import subprocess
import sys

import pytest

from context_hub.dream_runner import _build_cli_invocation, _headless_process_argv
from context_hub.knowledge_vault import _build_vault_cli_invocation


@pytest.mark.parametrize("suffix", ["medium", "high", "xhigh", "max"])
def test_stage_effort_does_not_override_an_explicit_model(suffix):
    model = "gemini-4-neon-" + suffix
    args = dict(executable="/bin/agy", prompt_text="Brief", timeout_seconds=80, model=model, effort="low")
    for command, stdin in (
        _build_cli_invocation("agy", **args),
        _build_vault_cli_invocation("agy", **args, read_only=True),
    ):
        assert command[command.index("--model") + 1] == model
        assert "--effort" not in command and stdin == "Brief"


@pytest.mark.parametrize("read_only", [True, False])
@pytest.mark.parametrize("kind", ["gemini", "agy"])
def test_knowledge_briefs_do_not_appear_in_process_arguments(kind, read_only):
    secret = "/help\nExample owner context"
    argv, stdin = _build_vault_cli_invocation(
        kind, executable=f"/bin/{kind}", prompt_text=secret, read_only=read_only, timeout_seconds=30,
    )
    assert stdin == secret
    assert all(secret not in arg for arg in argv)
    if kind == "agy":
        assert "--no-server" in argv and "--disable-slash-commands" in argv
        assert "--sandbox" in argv
        assert argv[argv.index("--mode") + 1] == ("plan" if read_only else "accept-edits")


def test_headless_invocation_isolated_from_shared_server_and_personal_integrations(tmp_path, monkeypatch):
    argv, stdin = _build_cli_invocation(
        "agy", executable="/bin/agy", prompt_text="Synthetic brief", timeout_seconds=60,
    )
    assert stdin == "Synthetic brief"
    assert "--no-server" in argv and "--sandbox" in argv
    assert argv[argv.index("--mode") + 1] == "plan"
    env = {"HOME": str(tmp_path / 'test home 安全 "path"')}
    monkeypatch.setattr(sys, "platform", "darwin")
    exe = _headless_process_argv(argv, env)
    assert exe[0] == "/usr/bin/sandbox-exec" and exe[-len(argv):] == argv
    assert env["HOME"] not in exe[exe.index("-p") + 1]
    for other in [["agy", "--interactive"], ["claude"], ["/usr/bin/script", "--no-server"]]:
        assert _headless_process_argv(other, env) == other
    monkeypatch.setattr(sys, "platform", "linux")
    assert _headless_process_argv(argv, env) == argv


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS additional OS sandbox")
def test_only_child_denied_read_and_write_of_personal_integrations(tmp_path):
    home = tmp_path / 'test user 中文 "X"'
    config = home / ".gemini" / "config"
    plugins = config / "plugins"
    plugins.mkdir(parents=True)
    fake = tmp_path / "agy"
    fake.write_text(
        "#!/bin/sh\n"
        'cd "$HOME/.gemini/config" || exit 2\n'
        '/bin/cat settings.json || exit 3\n'
        'for f in mcp_config.json plugins/probe.json; do\n'
        '  if /bin/cat "$f"; then exit 4; fi\n'
        '  if (echo replace > "$f"); then exit 5; fi\n'
        'done\n'
        'exit 0\n'
    )
    fake.chmod(0o700)
    (config / "settings.json").write_text("session")
    protected = [config / "mcp_config.json", plugins / "probe.json"]
    for file in protected:
        file.write_text("private")
    env = {**os.environ, "HOME": str(home)}
    run = subprocess.run(
        _headless_process_argv([str(fake), "--no-server"], env),
        env=env, capture_output=True, timeout=10, text=True,
    )
    assert run.returncode == 0 and run.stdout == "session"
    assert all(file.read_text() == "private" for file in protected)
