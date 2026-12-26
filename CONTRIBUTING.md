# Contributing to Raw Memory

Thank you for your interest in contributing to **Raw Memory**! We welcome bug reports, benchmark improvements, collector enhancements, UI polish, documentation, and community connector plugins.

---

## Development Setup

### Prerequisites
- **Python 3.12+** and [`uv`](https://docs.astral.sh/uv/)
- **Node.js 22+** (for `extensions/browser/` MV3 extension and Workbench JS checks)
- **macOS 14+ & Xcode Command Line Tools** (optional, only needed when editing `native/RawMemoryApp/`)

### Install & Run Checks

```bash
# Install Python engine + dev dependencies
uv sync --extra dev

# Run full lint, JS syntax check, engineering guards & pytest suite
make check-all

# Test & build the Read for Agent MV3 browser extension
make ext-test

# Build the native macOS desktop shell (macOS 14+ only)
make app
```

---

## Architecture & Engineering Invariants

Before opening a PR, please keep these core invariants in mind (enforced automatically by CI in `tests/test_engineering_guards.py`):

1. **Core Platform Neutrality**: Core packages (`packages/hub`, `packages/eval`, `packages/vault`, `native/RawMemoryApp`) must remain 100% platform-neutral. Never add third-party IM/social app-specific code, trademarks, or hardcoded registry URLs into core — build those as external community `.rmplugin` connectors using [`docs/PLUGIN_SDK.md`](docs/PLUGIN_SDK.md).
2. **Strict Local-First & Fail-Closed Privacy**: Never introduce undocumented cloud calls or telemetry. Malformed privacy/config files must fail closed with `.corrupt-*` backups.
3. **Synthetic Test Data Only**: Never commit real personal conversations, clipboard items, Vault entries, emails, or API keys. Every test fixture must use synthetic data.
4. **Schema & Contract First**: When updating event formats or MCP tools, update `schema/` and corresponding tests first.
5. **No Regressions on Public Benchmarks**: Retrieval/ranking changes should be verified against `LongMemEval-S`, `LoCoMo`, and the `RFC-0003` Reflexive Meta suite (see [`benchmarks/README.md`](benchmarks/README.md)).

---

## Pull Request & Multi-Session Worktree Workflow

1. Fork or create a dedicated worktree branched from `origin/main` using `<type>/<short-slug>` (e.g. `feat/obsidian-anchor`, `fix/vault-origin-check`):
   ```bash
   git worktree add "../.worktrees/<short-slug>" -b "<type>/<short-slug>" origin/main
   ```
   When running multiple parallel coding sessions, never edit directly in the shared primary `main` checkout.
2. Keep branches focused, rebase onto `origin/main` before merging, and remove the temporary worktree immediately after merge.
3. Include unit tests covering new behavior or bug fixes and run `make check-all` (and `make ext-test` if touching `extensions/browser/`) locally before pushing.
4. Fill out the PR template clearly, noting any privacy or schema impact.

## Building Community Connectors (`.rmplugin`)

Want to connect another app or data source (notes, calendars, issue trackers, chat apps) without modifying core?
Follow our **[Connector Plugin SDK Guide](docs/PLUGIN_SDK.md)** to scaffold, validate, pack, and publish standalone `.rmplugin` packages.

---

## 中文贡献速览

- **本地开发**：`uv sync --extra dev` → `make check-all`（覆盖 `ruff`、Workbench JS 语法检查、平台中立与安全守卫及全量 `pytest`）→ 浏览器扩展修改需执行 `make ext-test`。
- **核心原则**：核心引擎保持 100% 平台中立（第三方应用适配请以社区 `.rmplugin` 插件形式开发，见 [docs/PLUGIN_SDK.md](docs/PLUGIN_SDK.md)）；严禁提交任何个人真实数据或密钥；所有测试使用合成样例。
- **更多设计细节**：见 [AGENTS.md](AGENTS.md)、[RFC-0002](docs/rfc/0002-hub-v2-agent-curator.md) 与 [RFC-0003](docs/rfc/0003-meta-memory-benchmark.md)。
