# Read for Agent · Browser MV3 Extension (`extensions/browser`)

Local-first Manifest V3 extension for Chrome / Arc / Ego Lite / Edge / Brave (part of the **`X for Agent`** family powering **[Raw Memory](../../README.md)**):

See [浏览器上下文的证据边界](../../docs/browser-context.md) for attribution, privacy settings, known gaps and end-to-end verification. Use the matching Hub and Workbench versions. Foreground summaries and observed link navigation are enabled by default and locked to this device. Detailed click, scroll, submit and foreground events are opt-in. The sidebar is off on first install. No popup interaction is needed.

**Generic interaction prototype** — Enable 「通用内容与互动（实验）」 once in Settings for local object visibility, interaction outcomes and foreground media progress. It is off by default and requires a matching Hub. The observer uses semantic markup on eligible top-level pages. Scoped sites keep their existing route restrictions. See [the local test plan](../../docs/browser-context.md#通用内容与互动实验) for coverage and performance checks.

To add scoped per-post visibility and reaction capture, set `RAW_MEMORY_FEED_PROFILE` to the absolute path of a reviewed community `observer.json` before running the build. To compile additional profiles, set `RAW_MEMORY_FEED_PROFILES` to a list of file paths separated by the system path delimiter. Host sets must be disjoint. The extension treats these files as inert configuration. Install the matching Hub before using a multi-site build. It adds no extra manifest permissions. It applies only on the listed sites and routes. Post visibility and reactions are local-only. See the linked browser guide for offline acceptance and performance checks.

> Tip: Even before loading this extension, you can pull local Chrome / Arc / Ego Lite / Brave / Edge / Safari / Firefox reading history, search queries, and bookmarks via `uv run raw-collectors sync --collector browser`. Loading this MV3 extension adds full-page Defuddle Markdown extraction, 3-layer active dwell gating, append-only highlight capture, 1-click Pin with notes, and the Promnesia contextual sidebar.

- **3-Layer Effective Dwell Gate + Incognito Firewall** (`visibilityState` ∩ `chrome.windows.onFocusChanged` ∩ `chrome.idle` 60s): recovers live focus/idle state across MV3 Service Worker restarts and unconditionally blocks Incognito tabs.
- **Defuddle + Readability Markdown Extraction**: preserves headings, lists, links, and code fences while stripping chrome/nav clutter and redacting inline secrets.
- **Append-Only Highlights & Pins (L0-Safe)**: lingering selections (`> 1.2s`) and `copy` events emit dedicated `kind="excerpt"` events (and manual Pins emit `kind="page_pin"` with optional user notes). Each observation carries its own visit reference and sequence.
- **Dual-Port Local Auto-Discovery & Offline Spool**: works out of the box with both `http://127.0.0.1:8741` (`raw-memory serve`) and `http://127.0.0.1:8765` (`raw-memory-eval workbench`), with durable `chrome.storage.local` spooling (up to 500 events or 6 MiB, whichever comes first) and alarm retry.
- **SPA-Aware Promnesia Contextual Sidebar**: hooks `history.pushState`/`replaceState`/`popstate`, separates route identity from the sanitized URL, updates the toolbar badge with cross-channel match counts, and links straight back to Workbench.

## Build, Package & Load Unpacked

```bash
npm --prefix extensions/browser install
npm --prefix extensions/browser test
npm --prefix extensions/browser run package   # builds dist/ + dist-release/read-for-agent-mv3-v0.5.0.zip
```

Then open `chrome://extensions` → enable **Developer Mode** → **Load unpacked** → select `extensions/browser/dist/` (or distribute `extensions/browser/dist-release/read-for-agent-mv3-v0.5.0.zip`).
