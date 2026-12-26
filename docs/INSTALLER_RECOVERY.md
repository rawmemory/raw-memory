# Recoverable desktop installation

Use the [verified setup guide](AGENT_INSTALL.md) for a first install. The macOS installer prefers a user-installed uv. When none is available, it downloads an architecture-specific wheel from [PyPI](https://pypi.org/project/uv/0.14.0/#files) over HTTPS and checks its pinned SHA-256 before extraction. It checks the executable separately before first use and each time it reuses the private copy under `runtime/.rawmemory-uv-<version>`. It does not install Homebrew, modify shell configuration or place uv on PATH. A bad digest or a symlink at the private location stops installation. Leave the previous copy intact and verify where it came from.

All online indexes use the same CPython 3.12 wheel hashes from `uv.lock`. A missing wheel or incompatible release must fail rather than build source. For an older tag with different dependencies, use that release's reviewed installer or its trusted offline wheelhouse. Existing locally managed uv and Python installations are prerequisites you choose to trust. In offline mode no bootstrap download is allowed. The installer can reuse its verified private uv on later offline upgrades.

After a runtime dependency change, regenerate the embedded allowlist with `uv run python scripts/sync_installer_requirements.py --write`. Run the same command without `--write` to check both Mac architectures offline. For a uv refresh, verify both official wheel digests and the embedded executables, then update the bootstrap pins in `scripts/install-beta.sh` and `context_hub/upgrade.py` together. After reviewing all installer edits, refresh the Agent guide with `uv run python scripts/check_installer_integrity.py --write-guide-pin`. This command uses only the repository script. It never learns a trusted pin from a download. Run `bash -n scripts/install-beta.sh`, `shellcheck scripts/install-beta.sh`, and `uv run pytest tests/test_installer_recovery.py tests/test_cli_upgrade.py tests/test_agent_install_runbook.py` before release.

Check the guide locally without any flags. Once the website and release files are staged, compare the installer, guide, release metadata and website pin. Use the same check with downloaded response bodies after publishing. A matching set establishes byte identity, not notarization or installation success.

```sh
uv run python scripts/check_installer_integrity.py \
  --manifest "$ASSETS/RELEASE_MANIFEST.json" \
  --installer-copy "$SITE/install-beta.sh" --guide-copy "$SITE/agent-install.md" \
  --beta-template "$SITE/scripts/beta-page.html.in"
```

## Rollback and offline checks

The beta installer stages the extension and verifies the desktop bundle before it changes a working Python environment. A downloaded asset must have a matching SHA-256 sidecar. A missing sidecar in an explicitly selected local directory produces a warning. Use only trusted local packages, verify the release digests separately, and include the sidecars. Comparing a file with a hash from the same server cannot authenticate the publisher.

Each replaced path has a temporary sibling on its own volume. The installer preserves an existing runtime, including optional packages, while installing the updated wheel at the final absolute path. It checks all four CLI entry points before publishing links. Failure during activation restores the previous paths in reverse order. The archive, database and personal configuration are outside those slots. Modified Record for Agent skills stay in place. An optional package that fails verification is skipped.

An isolated offline check on macOS requires a local uv executable, Python 3.12, the trusted release assets, and a directory containing just their compatible, trusted runtime dependency wheels. This mode disables registry lookups and interpreter downloads. Choose separate application, binary, and data paths so the check leaves normal apps and LaunchAgents alone.

```sh
trial="$(mktemp -d)"
bash ./scripts/install-beta.sh --local-dir "$ASSETS" --wheelhouse "$WHEELS" \
  --apps-dir "$trial/Applications" --bin-dir "$trial/bin" \
  --data-dir "$trial/data" --no-launch
"$trial/bin/raw-memory" --version
uv pip check --python "$trial/data/runtime/bin/python"
```

Use `--tag` when testing a different release. For a fully cold test, use a new uv cache too. Keep the trial directory until validation is complete. Run `uv run pytest tests/test_installer_recovery.py` for the offline failure matrix.

## Interrupted installs

Normal errors and catchable termination signals run rollback. Power loss and uncatchable exits may leave a lock directory and partial replacements. Check `.rawmemory-install.lock/pid` under the chosen data directory and confirm no installer is active before recovering anything. Inspect the `.rawmemory-stage.*` directories at the affected destinations. Their `previous` entries hold earlier replacements and `was-absent` means there was no earlier path. Preserve both the current copy and the backup while restoring the last working version. A failed restoration prints the exact slot to inspect. Remove the stale lock only after this check.

The lock serializes installers using the same data root. Never share an application or binary destination between simultaneous installations with different data roots. If a running app had to quit before an activation failed, reopen the restored app manually. The installer cannot roll back changes made by other processes.
