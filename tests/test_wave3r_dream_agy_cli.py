"""Wave 3R-4 regression suite: `agy 1.6.4` CLI argv contract & tool-free `codex` MCP suppression."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from context_hub.dream_runner import (
    _analyze_codex_flag_rejection,
    _build_cli_invocation,
    _extract_cli_usage,
    _is_model_flag_error,
    _run_cli_with_model_fallback,
    _unwrap_cli_response_text,
)
from context_hub.knowledge_vault import _build_vault_cli_invocation

# Flags that consume the immediately following argv token as a string value per CLI `--help`.
_VALUE_TAKING_FLAGS: dict[str, set[str]] = {
    "agy": {
        "-p",
        "--print",
        "--prompt",
        "-i",
        "--prompt-interactive",
        "-r",
        "--resume",
        "--conversation",
        "--add-dir",
        "--agent",
        "--effort",
        "--hub-port",
        "--input-format",
        "--json-schema",
        "--log-file",
        "--mode",
        "--model",
        "--output-format",
        "--print-timeout",
        "--project",
        "--settings",
    },
    "claude": {
        "--add-dir",
        "--agent",
        "--append-system-prompt",
        "--mcp-config",
        "--model",
        "--output-format",
        "--permission-mode",
        "--system-prompt",
        "--tools",
    },
    "codex": {
        "-c",
        "--config",
        "-C",
        "--cd",
        "-m",
        "--model",
        "-o",
        "--output-last-message",
        "-p",
        "--profile",
        "-s",
        "--sandbox",
        "--color",
        "--effort",
        "--output-schema",
        "--web-search",
    },
    "gemini": {
        "-m",
        "--model",
        "-o",
        "--output-format",
        "-p",
        "--prompt",
        "-r",
        "--resume",
        "--approval-mode",
    },
}


def _assert_no_flag_swallowing(runner_kind: str, argv: list[str]) -> None:
    """Ensure no value-taking CLI flag is missing its argument or followed by another `--flag`."""
    assert argv, f"{runner_kind} argv must be non-empty"
    value_flags = _VALUE_TAKING_FLAGS[runner_kind]
    idx = 1
    while idx < len(argv):
        tok = argv[idx]
        if tok == "--":
            break
        if tok in value_flags:
            assert idx + 1 < len(argv), f"{runner_kind}: value-taking flag {tok!r} missing value in {argv!r}"
            val = argv[idx + 1]
            assert not val.startswith("-"), (
                f"{runner_kind}: value-taking flag {tok!r} would swallow flag-like token {val!r} in {argv!r}"
            )
            idx += 2
            continue
        idx += 1


def test_agy_invocation_omits_p_flag_and_keeps_prompt_on_stdin() -> None:
    prompt = '/help\n--sandbox\nPERSONAL_BRIEF_SECRET_888\nReply ONLY with {"ok":true}'
    argv, stdin_text = _build_cli_invocation(
        "agy",
        executable="/usr/local/bin/agy",
        prompt_text=prompt,
        timeout_seconds=180,
        model="gemini-4-carbon-low",
        effort="low",
    )

    # `agy 1.6.4` treats `-p`/`--print`/`--prompt` as string-valued flags; piped headless stdin
    # must omit `-p` so `--sandbox` is never swallowed and personal prompts never touch argv.
    assert "-p" not in argv
    assert "--print" not in argv
    assert "--prompt" not in argv
    assert "--sandbox" in argv
    assert "--disable-slash-commands" in argv
    assert argv[argv.index("--output-format") + 1] == "json"
    assert argv[argv.index("--print-timeout") + 1] == "180s"
    assert argv[argv.index("--model") + 1] == "gemini-4-carbon-low"
    assert argv[argv.index("--effort") + 1] == "low"
    assert stdin_text == prompt
    assert all("PERSONAL_BRIEF_SECRET_888" not in tok for tok in argv)
    _assert_no_flag_swallowing("agy", argv)

    # Timeout clamps safely to >= 30s and rejects hyphen-prefixed model/effort injections.
    argv_min, stdin_min = _build_cli_invocation(
        "agy",
        executable="/usr/local/bin/agy",
        prompt_text=prompt,
        timeout_seconds=5,
        model="--dangerously-skip-permissions",
        effort="--sandbox",
    )
    assert argv_min[argv_min.index("--print-timeout") + 1] == "30s"
    assert "--model" not in argv_min
    assert "--effort" not in argv_min
    assert "--dangerously-skip-permissions" not in argv_min
    assert stdin_min == prompt
    _assert_no_flag_swallowing("agy", argv_min)


@pytest.mark.parametrize("runner_kind", ["agy", "claude", "codex", "gemini"])
@pytest.mark.parametrize(
    ("model", "effort"),
    [
        (None, None),
        ("gemini-4-carbon-low", "low"),
        ("gpt-5.4-mini", "medium"),
        ("--evil-flag", "ultra"),
    ],
)
def test_all_dream_backends_guard_against_flag_swallowing_and_argv_prompt_leak(
    runner_kind: str,
    model: str | None,
    effort: str | None,
) -> None:
    secret_prompt = "SECRET_DAILY_BRIEF_TOKEN_99123\nReturn JSON only."
    argv, stdin_text = _build_cli_invocation(
        runner_kind,
        executable=f"/bin/{runner_kind}",
        prompt_text=secret_prompt,
        timeout_seconds=120,
        model=model,
        effort=effort,
    )

    assert argv[0] == f"/bin/{runner_kind}"
    assert stdin_text == secret_prompt
    assert all("SECRET_DAILY_BRIEF_TOKEN_99123" not in tok for tok in argv)
    _assert_no_flag_swallowing(runner_kind, argv)

    # Extra explicit guard: `-p` must never sit directly before a `--flag` on string-valued `-p` CLIs.
    if runner_kind in {"agy", "codex", "gemini"} and "-p" in argv:
        p_idx = argv.index("-p")
        assert p_idx + 1 < len(argv)
        assert not argv[p_idx + 1].startswith("-")


def test_codex_tool_free_invocation_suppresses_external_mcp_boot() -> None:
    argv, stdin_text = _build_cli_invocation(
        "codex",
        executable="/usr/local/bin/codex",
        prompt_text="prompt payload",
        timeout_seconds=180,
        model="gpt-5.4-mini",
        effort="low",
    )

    assert argv[:2] == ["/usr/local/bin/codex", "exec"]
    assert "--ephemeral" in argv
    assert argv[argv.index("--sandbox") + 1] == "read-only"
    # `--ignore-user-config` prevents loading `$CODEX_HOME/config.toml` (all external MCP servers,
    # hooks, plugins) while preserving `$CODEX_HOME` auth; `--skip-git-repo-check` is required
    # because `dream_runs/<run_key>` is not a trusted Git repository.
    assert "--ignore-user-config" in argv
    assert "--skip-git-repo-check" in argv
    assert "--json" in argv
    assert argv[argv.index("-m") + 1] == "gpt-5.4-mini"
    assert argv[argv.index("-c") + 1] == "model_reasoning_effort=low"
    assert all("mcp_servers" not in tok for tok in argv)
    assert argv[-1] == "-"
    assert stdin_text == "prompt payload"
    _assert_no_flag_swallowing("codex", argv)


def test_codex_fallback_handles_legacy_flag_rejection_and_chatgpt_unsupported_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ok_jsonl = "\n".join(
        [
            json.dumps({"type": "thread.started", "thread_id": "t_1"}),
            json.dumps({"type": "turn.started"}),
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {"id": "item_0", "type": "agent_message", "text": '{"ok": true}'},
                }
            ),
            json.dumps(
                {
                    "type": "turn.completed",
                    "usage": {"input_tokens": 1200, "output_tokens": 25, "reasoning_output_tokens": 0},
                }
            ),
        ]
    )

    # Case 1: legacy codex rejects `--ignore-user-config` -> drops only that flag, preserves model/effort/--json.
    seen_legacy: list[list[str]] = []

    def _fake_legacy_ignore_cfg(argv: list[str], **_kw: Any):
        seen_legacy.append(list(argv))
        if "--ignore-user-config" in argv:
            return (2, "", "error: unexpected argument '--ignore-user-config' found", False)
        return (0, ok_jsonl, "", False)

    monkeypatch.setattr("context_hub.dream_runner._run_subprocess_with_pgkill", _fake_legacy_ignore_cfg)
    rc, out, _err, timed_out, label, usage = _run_cli_with_model_fallback(
        "codex",
        executable="/bin/codex",
        prompt_text="hello",
        timeout_seconds=60,
        run_dir=tmp_path,
        env={},
        model="gpt-5.4-mini",
        effort="low",
    )
    assert rc == 0 and not timed_out
    assert len(seen_legacy) == 2
    assert "--ignore-user-config" in seen_legacy[0]
    assert "--ignore-user-config" not in seen_legacy[1]
    assert "--skip-git-repo-check" in seen_legacy[1]
    assert "--json" in seen_legacy[1]
    assert seen_legacy[1][seen_legacy[1].index("-m") + 1] == "gpt-5.4-mini"
    assert seen_legacy[1][seen_legacy[1].index("-c") + 1] == "model_reasoning_effort=low"
    assert label == "gpt-5.4-mini"
    assert json.loads(_unwrap_cli_response_text("codex", out)) == {"ok": True}
    assert usage["input_tokens"] == 1200 and usage["output_tokens"] == 25

    # Case 2: ChatGPT-authenticated codex rejects `-m gpt-5.4-mini` with `model is not supported`
    # -> drops `-m`, keeps `--ignore-user-config` + `--skip-git-repo-check` + `--json` + `medium` effort.
    chatgpt_err = json.dumps(
        {
            "type": "turn.failed",
            "error": {"message": "The 'gpt-5.4-mini' model is not supported when using Codex with a ChatGPT account."},
        }
    )
    assert _is_model_flag_error("", chatgpt_err) is True
    assert _analyze_codex_flag_rejection(
        "",
        chatgpt_err,
        current_model="gpt-5.4-mini",
        current_effort="low",
    ) == ("", "medium", True, True)

    seen_chatgpt: list[list[str]] = []

    def _fake_chatgpt_account(argv: list[str], **_kw: Any):
        seen_chatgpt.append(list(argv))
        if "-m" in argv:
            return (1, chatgpt_err, "", False)
        return (0, ok_jsonl, "", False)

    monkeypatch.setattr("context_hub.dream_runner._run_subprocess_with_pgkill", _fake_chatgpt_account)
    rc2, out2, _err2, timed_out2, label2, _usage2 = _run_cli_with_model_fallback(
        "codex",
        executable="/bin/codex",
        prompt_text="hello",
        timeout_seconds=60,
        run_dir=tmp_path,
        env={},
        model="gpt-5.4-mini",
        effort="low",
    )
    assert rc2 == 0 and not timed_out2
    assert len(seen_chatgpt) == 2
    assert "-m" in seen_chatgpt[0]
    assert "-m" not in seen_chatgpt[1]
    assert "--ignore-user-config" in seen_chatgpt[1]
    assert "--skip-git-repo-check" in seen_chatgpt[1]
    assert seen_chatgpt[1][seen_chatgpt[1].index("-c") + 1] == "model_reasoning_effort=medium"
    assert label2 == "default(medium)"
    assert json.loads(_unwrap_cli_response_text("codex", out2)) == {"ok": True}


def test_agy_model_fallback_preserves_safe_stdin_argv_and_unwraps_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agy_ok = json.dumps(
        {
            "conversation_id": "conv_1",
            "status": "SUCCESS",
            "response": '{"ok": true}\n',
            "duration_seconds": 6.4,
            "num_turns": 1,
            "usage": {"input_tokens": 4100, "output_tokens": 12, "thinking_tokens": 0, "cache_read_tokens": 2000},
        }
    )
    seen: list[tuple[list[str], str | None]] = []

    def _fake_agy(argv: list[str], *, stdin_text: str | None = None, **_kw: Any):
        seen.append((list(argv), stdin_text))
        if "--model" in argv:
            return (1, '{"status":"ERROR","error":"invalid model selection"}', "", False)
        return (0, agy_ok, "", False)

    monkeypatch.setattr("context_hub.dream_runner._run_subprocess_with_pgkill", _fake_agy)
    rc, out, _err, timed_out, label, usage = _run_cli_with_model_fallback(
        "agy",
        executable="/bin/agy",
        prompt_text='Reply ONLY with {"ok":true}',
        timeout_seconds=90,
        run_dir=tmp_path,
        env={},
        model="deprecated-model",
        effort="low",
    )
    assert rc == 0 and not timed_out
    assert len(seen) == 2
    for argv_attempt, stdin_attempt in seen:
        assert "-p" not in argv_attempt
        assert "--sandbox" in argv_attempt
        assert "--disable-slash-commands" in argv_attempt
        assert argv_attempt[argv_attempt.index("--output-format") + 1] == "json"
        assert stdin_attempt == 'Reply ONLY with {"ok":true}'
        _assert_no_flag_swallowing("agy", argv_attempt)
    assert "--model" in seen[0][0]
    assert "--model" not in seen[1][0]
    assert label == "default"
    assert json.loads(_unwrap_cli_response_text("agy", out)) == {"ok": True}
    assert _extract_cli_usage("agy", out) == {
        "input_tokens": 4100,
        "output_tokens": 12,
        "thinking_tokens": 0,
        "cached_input_tokens": 2000,
    }


def test_repo_wide_agy_invocations_never_place_flag_after_dash_p() -> None:
    """Guard sibling vault builder and all package source files against `-p`, `--flag` regressions."""
    v_argv, _ = _build_vault_cli_invocation(
        "agy",
        executable="/bin/agy",
        prompt_text="[RAW_MEMORY_HEADLESS_DREAM]\nLint vault",
        read_only=True,
        timeout_seconds=60,
        model="gemini-4-carbon-low",
        effort="low",
    )
    _assert_no_flag_swallowing("agy", v_argv)

    repo_root = Path(__file__).resolve().parents[1]
    bad_pattern = re.compile(r'["\'](?:-p|--print|--prompt)["\']\s*,\s*["\']--[a-z]')
    offenders: list[str] = []
    for py_file in (repo_root / "packages").rglob("*.py"):
        text = py_file.read_text(encoding="utf-8", errors="ignore")
        if "agy" not in text:
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            if "--sandbox" in line or "-p" in line or "--print" in line:
                window = "\n".join(text.splitlines()[max(0, lineno - 1) : lineno + 2])
                if bad_pattern.search(window) and "agy" in "\n".join(
                    text.splitlines()[max(0, lineno - 10) : lineno + 3]
                ):
                    offenders.append(f"{py_file.relative_to(repo_root)}:{lineno}")
    assert not offenders, f"Found `-p` immediately followed by a `--flag` in agy invocation(s): {offenders}"
