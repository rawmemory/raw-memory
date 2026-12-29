# Bundled connector delivery

The beta.11 candidate uses 13 approved connector namespaces. Listing the catalog
performs no installation, source query, login or permission prompt. The owner
must confirm a scope before activation. Existing installations and settings are
never silently replaced.

## Reproduce the assets

Use two clean local checkouts of the community connector repository.
The device-bound base is `2d6b9b6182e6f840537d8cf50628d3818b3a6d4d`.
The recovery candidate is `7904c475f9d956180cf17d9cc545a3e6ffdd3039`.

```sh
uv run python scripts/sync_bundled_connectors.py \
  --source "$DEVICE_BOUND_BASE" --recovery-source "$RECOVERY_CANDIDATE" --check
uv run pytest tests/test_bundled_connectors.py tests/test_bundled_connector_delivery.py \
  tests/test_workbench_connector_setup.py tests/test_engineering_guards.py
```

The importer pins each input inventory including the full release manifest.
It accepts the approved 13-source base plus selected updates to mail, document
and developer activity drivers. The recovery checkout includes a fourteenth
reading source, which stays external. The installer never imports additional
actions, credentials, executable paths, external settings or new namespaces.

Ten drivers retain the 0.3.2 base. Three carry the 0.3.4 updates under the
bundled scope contract. The importer verifies each base SDK copy before
applying the hash-pinned capture receipt backport. Reversing this patch
restores the base SDK byte for byte. The SDK retains device-bound Hub
capability checks and reevaluates owner settings during delivery. The document driver strips unsolicited
excerpts and bodies for metadata-only selections, including continuation pages.
The mail driver imports bounded process and file-placeholder helpers. It
excludes automatic mailbox scanning and implicit inboxes.

For a reviewed update, change the input pins only after source review, rerun
the same command without `--check`, then recheck the generated assets. Each
archive contains exactly one manifest, its license, the scope module, the
driver and the delivery SDK. The asset lock covers both source inventories,
the generated files, scope module and 13 final archives.

## Capture receipts and independent source checks

The importer applies `sdk-capture-receipt.patch` to the approved delivery
SDK and the two driver receipt patches after their coverage backports.
The corresponding local community connector candidate is
`aac5cf27af784a991edb26361d79f1a111762a0d`. The two pinned inputs above
are sufficient for an offline rebuild without this candidate checkout.
The SDK consumes an optional host run marker before starting any provider
and attaches it only to batch POSTs on the existing loopback transport.
The marker carries no authority. Never log it or store it in a checkpoint.

For an acknowledged run, `emit_summary` reports an aggregate
[`capture-receipt-v1`](../PLUGIN_SDK.md). Missing totals remain unknown.
The SDK records pagination and counts bodies it clipped while building
candidate events, before paging or deduplication. Driver-specific limits
can occur earlier. An upstream search is a sample even when the page is
short. A full search page adds `source_cap`. Repository history in progress
adds `pagination` and has no inferred count of unvisited commits.
For note inventories, `discovered` counts selected in-size resident files
and placeholders only when all selected inventories returned without errors.
`read` counts this run's successful note reads. `filtered` counts empty,
template and unchanged candidates omitted after reading. `pending` counts
unattempted dirty candidates. Placeholders remain `unavailable` until
resident. Requests for download do not increase the read count.

Use `build_capture_reference` separately with an independently enumerated,
authorized source population. It returns a local `capture-reference-v1`
object. Only the caller can attest to a complete enumeration. Never derive
this inventory from Hub events or attach it to stdout or a receipt.
Verify with `uv run pytest tests/test_bundled_capture_receipt.py tests/test_bundled_connector_delivery.py tests/test_bundled_connectors.py`.

## Floating all-day calendar dates (REC-327)

The offline importer applies the hash-pinned
`scripts/connector_backports/lark-calendar-floating-dates.patch` to the
calendar driver before adding the existing local scope guard. The patch
contains the driver-only change from the local community connector candidate
`14d5358eac13d1325219f500d5928e3d55628e56` relative to `d2c0055`.
It is included here so the two inventories above plus Git suffice to rebuild
the bundle without fetching a candidate revision. The SDK, scopes, other
drivers and existing installations stay unchanged.

Floating date-only entries use local midnight at each endpoint, including
23- and 25-hour days. Explicit zones, instants and task defaults retain their
original semantics. Run `uv run pytest tests/test_bundled_connector_delivery.py -k floating`
to exercise the installed archive with a synthetic provider and loopback Hub.
Remove this backport when the approved upstream inventory includes it.

## Mail permissions

The Gmail API switch is off by default. Existing approvals keep their prior
shape and never select the API. Enabling the API requires a separate user
decision and a pre-authorized, dedicated read-only profile. See the local
recovery checkout at `plugins/rawmemory-connector-mail/README.md` for setup.
The plugin never opens a login session. It only reads the last 14 days,
excluding spam and trash. The API and legacy adapter cannot both be selected.
API messages stay device-bound and local-only. No attachment download is requested.

When throttled, the API path honors a bounded provider retry time and keeps
unverified details pending. The mailbox batch path checks the returned message
IDs. The document path follows bounded cursors, reports pending delivery and
skips unchanged records before applying its cap. GitHub marks partial repository
coverage and malformed rows as degraded. Offline tests use isolated stores,
synthetic provider responses and real loopback delivery.

## Commit history and note recovery

The importer applies the reviewed `github-coverage.patch` and
`obsidian-coverage.patch` after adding the scope guard. Rebuild and check both
pinned inventories with the command above. Both new allowlists are empty by
default and omitted from old approval records. Narrowing either scope aborts
in-flight delivery. This bundle does not replace community plugins already
installed on a device. Verify the running driver before claiming recovery.

### GitHub

The existing personal feed still requests recent commits authored by the
signed-in user. A full response reports `personal_commits_recent_limit`. The
`repos` field still authorizes workflows and releases only. The separate
`commit_repos` list accepts up to eight explicit owner/repository pairs. It
reads all authors on their default branches for the past 30 days, even if
the personal feed is off. No implicit repository discovery is used.

Use the signed-in [GitHub CLI](https://cli.github.com/manual/gh_api) and
[List commits](https://docs.github.com/en/rest/commits/commits#list-commits)
with a fixed head SHA, time boundary and page number. Each sync selects one
repository in rotation and requests up to 100 entries. Only an acknowledged
page advances its cursor. An exact multiple of 100 requires one final empty
page. A changed head starts a new sweep including old-dated commits pushed
late. An interrupted sweep older than a day restarts at the current window.
The driver keeps an account digest, checks the identity again before delivery,
and rejects mismatched repositories, repeated pages or invalid rows. A
repository page in progress is reported as `repo_commits_pending`. This
is not a denominator for unselected repositories, other branches or the
personal activity feeds.

### Obsidian

`vault_paths` is the complete list of enabled roots. Only named Obsidian
vaults with a local `.obsidian` directory are selectable inside the two
supported iCloud document directories under macOS Library. Hidden folders,
excluded relative paths, symlinks and multiply linked files are skipped.
A read failure or change during a read leaves the previous record pending.
Eligible resident Markdown is nonempty and at most 2 MiB per note. Inventory
errors and scans exceeding 50,000 files report incomplete coverage. After
dirty files, idle syncs reconcile up to 16 notes against the Hub by
idempotent delivery, respecting withdrawals. A matching checkpoint alone
is not evidence of a live index entry.

`download_vault_paths` must be a subset of the selected roots. On macOS a
normal sync can request up to three verified cloud placeholders there via
the system download command. The driver never evicts a file. Inventory
alone never requests a download. Retry metadata contains digests and times.
Requests cool down for 30 minutes and untried files take priority. Count
a successful request only as pending until a subsequent scan sees resident
bytes and the Hub acknowledges delivery. Placeholders in any selected vault
keep the summary degraded even when another vault delivered local notes.

Exercise the installed archives, provider failures and scope revocation with
`uv run pytest tests/test_bundled_connector_delivery.py tests/test_bundled_connectors.py`.
The synthetic provider and FileProvider flags require no account or cloud access.

## Full resident note bodies

The hash-pinned delivery SDK patch also batches by actual encoded JSON size.
The target is 2 MiB per POST or the driver count, whichever is reached first.
One larger event travels alone. A single request above 16 MiB fails without
advancing the checkpoint. The compatible manifest validator accepts at most
2,097,152 characters. Other bundled sources keep their declared body limits.

Only the resident note manifest raises its body ceiling to match its existing
2 MiB input bound. The importer applies `obsidian-full-body.patch` after the
capture receipt update. After normal edits, recheck selected resident notes
larger than 120,000 bytes lacking a full-body checkpoint. Never treat byte
length alone as evidence of truncation. The unchanged content digest suppresses
unnecessary migration deliveries. Preserve each native ID and timestamp, and
record progress only after acknowledged batches. The 8 MiB staging watermark
may be exceeded by one bounded event. Later dirty notes wait for the next sync.
Rolling verification still reconciles residents separately.

Use a compatible host before upgrading an independently installed plugin.
An older validator rejects a manifest above 262,144 characters. Run
`uv run pytest tests/test_bundled_connector_delivery.py -k resident_note_upgrade`
to verify the real plugin process, HTTP receipt, blob tail, retry and withdrawal.
