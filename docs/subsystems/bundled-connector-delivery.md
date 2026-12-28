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
bundled scope contract. The importer takes the delivery SDK byte for byte
from the base. It retains device-bound Hub capability checks and reevaluates
owner settings during delivery. The document driver strips unsolicited
excerpts and bodies for metadata-only selections, including continuation pages.
The mail driver imports bounded process and file-placeholder helpers. It
excludes automatic mailbox scanning and implicit inboxes.

For a reviewed update, change the input pins only after source review, rerun
the same command without `--check`, then recheck the generated assets. Each
archive contains exactly one manifest, its license, the scope module, the
driver and the delivery SDK. The asset lock covers both source inventories,
the generated files, scope module and 13 final archives.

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
