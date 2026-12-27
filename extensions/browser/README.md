# Read for Agent · Browser MV3 Extension (`extensions/browser`)

Local-first Manifest V3 extension for Chrome / Arc / Ego Lite / Edge / Brave (part of the **`X for Agent`** family powering **[Raw Memory](../../README.md)**):

Choose one package per browser profile. The desktop companion handles ordinary pages, feed activity, right-click Note, and opt-in AI conversation observation & history sync across 8 supported web AI sites (stored locally with a matching Workbench; AI sites remain excluded from ordinary page capture even when AI capture is off). The [manual desktop edition](#manual-desktop-edition) also supports saving the loaded text of an open conversation. The [store review build](#store-review-build) starts with collection off and has its own permission flow. Running multiple copies generates separate identifiers for the same visit.

**Desktop companion.** Once capture is enabled, assistants you manually connect on this Mac can use new records. An assistant may send retrieved content to its model provider. Remote access needs separate authorization. Pause collection or exclude domains to stop future capture. Withdraw existing records in the Workbench.

Use the matching Hub and Workbench versions. New activity, reading, feed and object observations, link navigation, Notes and feed excerpts are device-bound. The extension checks each destination before sending these records. Older services receive a restricted copy. Upgrading preserves prior restrictions on saved and queued records. If you restricted clips in an earlier version, you can opt in for future clips in extension settings. The store edition keeps its separate consent controls.

Foreground summaries and observed link navigation are enabled by default. Detailed click, scroll, submit and foreground events are opt-in. The desktop sidebar is off on first install. To query related records for the current page, pair the extension with Vault and explicitly enable the sidebar. See [浏览器上下文的证据边界](../../docs/browser-context.md) for attribution, known gaps and end-to-end verification.

To undo a new clip, Note or pinned page on a matching Workbench, use the same browser installation that saved it. The extension keeps an installation-specific undo credential in local extension storage. It grants no read access and does not require Vault pairing. If you reinstall or cannot undo an older record, delete it in the Workbench.

**Generic interaction prototype** — Enable 「通用内容与互动（实验）」 once in Settings for local object visibility, interaction outcomes and foreground media progress. It is off by default and requires a matching Hub. The observer uses semantic markup on eligible top-level pages. Scoped sites keep their existing route restrictions. See [the local test plan](../../docs/browser-context.md#通用内容与互动实验) for coverage and performance checks.

To add scoped per-post visibility and reaction capture, set `RAW_MEMORY_FEED_PROFILE` to the absolute path of a reviewed community `observer.json` before running the build. To compile additional profiles, set `RAW_MEMORY_FEED_PROFILES` to a list of file paths separated by the system path delimiter. Host sets must be disjoint. The extension treats these files as inert configuration. Install the matching Hub before using a multi-site build. It adds no extra manifest permissions. It applies only on the listed sites and routes. An assistant you manually connect on this computer can retrieve newly captured post views and reactions. Remote clients cannot retrieve those events. See the linked browser guide for offline acceptance and performance checks.

> Tip: Even before loading this extension, you can pull local Chrome / Arc / Ego Lite / Brave / Edge / Safari / Firefox reading history, search queries, and bookmarks via `uv run raw-collectors sync --collector browser`. Loading this MV3 extension adds full-page Defuddle Markdown extraction, 3-layer active dwell gating, append-only highlight capture, 1-click Pin with notes, and the Promnesia contextual sidebar.

- **3-Layer Effective Dwell Gate + Incognito Firewall** (`visibilityState` ∩ `chrome.windows.onFocusChanged` ∩ `chrome.idle` 60s): recovers live focus/idle state across MV3 Service Worker restarts and unconditionally blocks Incognito tabs.
- **Defuddle + Readability Markdown Extraction**: preserves headings, lists, links, and code fences while stripping chrome/nav clutter and redacting inline secrets.
- **Append-Only Highlights & Pins (L0-Safe)**: lingering selections (`> 1.2s`) and `copy` events emit dedicated `kind="excerpt"` events (and manual Pins emit `kind="page_pin"` with optional user notes). Each observation carries its own visit reference and sequence.
- **Dual-Port Local Auto-Discovery & Offline Spool**: works out of the box with both `http://127.0.0.1:8741` (`raw-memory serve`) and `http://127.0.0.1:8765` (`raw-memory-eval workbench`), with durable `chrome.storage.local` spooling (up to 500 events or 6 MiB, whichever comes first) and alarm retry.
- **SPA-Aware Promnesia Contextual Sidebar**: hooks `history.pushState`/`replaceState`/`popstate`, separates route identity from the sanitized URL, updates the toolbar badge with cross-channel match counts, and links straight back to Workbench.

## Install Read for Agent

The [Raw Memory installer](https://rawmemory.app/beta) and direct download use the same file, `read-for-agent-mv3-v0.5.0.zip`. Load `~/.local/share/context-hub-v2/extensions/browser/dist` as an unpacked extension. If an early beta.9 installation lacks feed support, rerun the installer and reload the extension and open tabs. Keep the same directory to preserve browser settings.

The extension includes [three reviewed feed profiles](https://github.com/BENZEMA216/rawmemory-connectors/tree/5b9723a14de8ee61ae14057ff264a4b2ccc5d6b1/browser-plugins). On supported routes, visible items and observed interaction outcomes are recorded locally by default. Turn off feed capture in extension settings to stop these observations. Explicit settings, blocked domains and private browsing exclusions still apply.

With default reading settings, eligible ordinary HTTPS pages can leave a truncated preview after ten seconds of foreground time. At thirty seconds a Markdown snapshot can replace that preview for the same visit. See the [capture contract](../../docs/browser-context.md) for limits and offline tests.

### Connect web AI conversations in the desktop companion

1. Open an existing supported conversation and select **对话接入** in the extension. The receiver check sends no conversation content. It uses the address saved in the extension, normally the Workbench on port 8765. The general online indicator can refer to another local service.
2. If the extension is unpaired, click **复制 ID** and then **打开配对页**. Confirm the ID in the Workbench. In older versions, open **AI 对话 → 历史导入 → 浏览器扩展配对** manually. Return to the extension and choose **重新检查**.
3. Select the sites you want to capture and save. Existing tabs with the active content script pick up this change. Reload tabs opened before installing or reloading the extension.
4. Check the visible message count and the last receipt. The AI queue shows the observation time of the oldest pending message. Use **重试补传** after resolving a connection issue. A ready receiver confirms pairing only. Check the saved conversation in the Workbench to verify its contents.

Only visible, settled messages on opted-in sites are eligible. Pending messages can remain in this browser profile until the Workbench accepts them. The queue cannot measure messages never observed. Syncing history requires a separate action.

## Build and verify the package

Release packaging requires local copies of all three reviewed profiles. A missing or changed input stops packaging. The development command `npm --prefix extensions/browser run build` can use synthetic profiles for offline tests.

```bash
git clone https://github.com/BENZEMA216/rawmemory-connectors.git ../rawmemory-connectors
git -C ../rawmemory-connectors checkout --detach 5b9723a14de8ee61ae14057ff264a4b2ccc5d6b1
PROFILE_DIR="$(cd ../rawmemory-connectors/browser-plugins && pwd)"
export RAW_MEMORY_FEED_PROFILE="$PROFILE_DIR/public-timeline/observer.json"
export RAW_MEMORY_FEED_PROFILES="$PROFILE_DIR/note-stream/observer.json:$PROFILE_DIR/forum-stream/observer.json"
npm --prefix extensions/browser ci
npm --prefix extensions/browser test
npm --prefix extensions/browser run package
```

The packager checks the manifest name, description and version. It copies the reviewed runtime assets (ten for desktop including `ai_metadata_main.js`, nine for `--store`) into a temporary folder, checks for linked files, and normalizes their times and modes. Unrelated development files stay out of the archive.

Check the ZIP and its SHA-256 sidecar in `extensions/browser/dist-release/`. The browser numeric version is `0.5.0` and the display version is `0.5.0-beta.10`.

## Manual desktop edition

With the same reviewed profile inputs, run `npm --prefix extensions/browser run package:visible`. This stages the desktop build with two additional scripts and produces `dist-release/read-for-agent-visible-v0.5.0.zip` plus a checksum. Use it alone in a dedicated normal profile. Its ordinary reading features and host permissions match the desktop companion. Incognito access is disabled. This option cannot be combined with `--store`.

Open a supported conversation, wait for a complete reply and click **预览本页对话** in the popup. This explicit step reads loaded message text from that one page. It does not request a history list, fetch images or post the conversation. The popup displays a count. To download a plaintext file containing the recognized text and identifiers, click **保存 JSON**. Avoid shared or cloud-synced download locations. A changed page, replacement tab or preview older than two minutes requires a new preview. The popup does not certify that the download succeeded.

In a matching local Workbench, use **数据源 → AI 对话 → 历史导入** to compare the file and then explicitly import it. The [import guide](../../channels/ai-chat/README.md) explains missing messages, manual assistant connections, unverified authors and withdrawal checks. Only visible text on recognized HTTPS routes is supported. A downloaded file cannot measure complete account coverage.

### Toolbar sizing check

Run `python3 scripts/smoke_browser_popup.py extensions/browser/dist extensions/browser/dist-store`
from the repository root with Python Playwright and Chromium installed. You can also
pass directories unpacked from the ZIPs. The test uses disposable profiles and opens
the actual toolbar action. Check a 320 px wide tab separately. A tab alone can hide
a sizing regression because the toolbar starts with a near-zero viewport.

## Store review build

With the same reviewed profile inputs, run `npm --prefix extensions/browser run package:store`. The build writes `dist-store/` and `dist-release/read-for-agent-store-v0.5.0.zip` with a SHA-256 sidecar. It never updates a desktop installation. A local ZIP or an unpacked test build does not imply publication, review approval or automatic updates.

1. Start a matching local Hub. In a clean test profile on Chromium 120 or newer, load the extracted ZIP. Before consent, confirm that no reading script is registered. The extension does not inspect the active page in the welcome panel.
2. Open the popup. Read the disclosure and choose whether to include supported feeds and links between pages. Capture and connecting an assistant are separate choices. Agree and grant access to HTTP and HTTPS pages in the browser prompt. Denying either step keeps reading off. Reload previously open pages.
3. Read a test article, save a selection, undo it, and save the same selection again. The earlier record stays withdrawn. Check the preview, full capture, pending count and delivery status separately. Manually connect one local assistant in Workbench and verify recall of the new selection. Confirm that previously restricted records remain protected and that no other client was connected.
4. Pause a site from its tab to exclude it from this extension. Browser history import has separate desktop controls. Stop under **Manage access** to remove site access, unregister the script and clear unsent items. Manage delivered records in Workbench. After a fresh consent, old documents must reload to start a new session.
5. Disconnect the Hub, save a selection, restart the browser, reconnect the Hub and retry. Check that only one copy was delivered. Repeat with access revoked before reconnecting and confirm that nothing queued is sent. A damaged exclusion list requires an explicit repair and fresh consent.

The store build grants only loopback host patterns at install time. Delivery uses the two fixed HTTP endpoints on `127.0.0.1`, ports 8765 and 8741. It uses storage for settings and pending records, alarms for retries, idle state to avoid crediting unattended reading, context menus for manual saves and scripting to register the reader after consent. There is no static content script, incognito access, desktop pairing or form fill. Packaging checks the emitted scripts and permission sets. See the [privacy policy](https://rawmemory.app/privacy).
