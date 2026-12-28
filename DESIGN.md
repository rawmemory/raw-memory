# Raw Memory · Visual & Interaction Design System (`DESIGN.md`)

> Single source of truth for Raw Memory's Workbench UI (`packages/eval/src/context_eval/workbench_assets/`) and native macOS surfaces (`native/RawMemoryApp/`). Grounded directly in the Material Design 3 semantic token architecture in `packages/eval/src/context_eval/workbench_assets/workbench.css`.

Every new page, component, refactor, and review across **Today**, **Memory Atlas**, **Knowledge**, **Data Channels**, **Agents & Plugins**, **Vault**, and **macOS Native Panels** MUST conform to this contract.

---

## 1. Design Philosophy

Raw Memory is a **calm, local-first personal memory and context engine** — not a noisy monitoring dashboard and not a media reader.

1. **Content First, Chrome Quiet**: 95% achromatic neutral surfaces and editorial ink let human prose, Markdown notes, voice transcripts, and memory decisions carry visual weight.
2. **Structural Elevation Over Color Noise**: Separate hierarchy through three crisp surface tiers and subtle shadows — never through colored borders, left-stripe bars, or rainbow pill walls.
3. **Honest Privacy & Provenance States**: Privacy boundaries (`local_only` vs `shareable`), verification states (machine transcript vs owner-verified), and read-only mount semantics are communicated calmly, unambiguously, and without dark patterns.
4. **Zero External Dependencies**: 100% local system typography (`--md-sys-typescale-font-sans`, `--md-sys-typescale-font-mono`), zero CDN fonts or icon scripts, full Light & Dark parity.

---

## 2. Three-Tier Surface Hierarchy (`workbench.css` M3 Scale)

All layouts are strictly organized into **three primary visual tiers** (plus transient floating overlays). Never invent ad-hoc intermediate gray layers.

| Tier | Role | Surface Token | Light | Dark | Corner / Elevation | Typical Surfaces |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Tier 0 · Canvas (`Z0`)** | Recessed page backdrop | `--md-sys-color-surface-base` (`--bg`) | `#F4F4F5` | `#131314` | Flat · `--md-sys-elevation-0` | Page background behind cards, split-pane gutters, sticky topbar blur base |
| **Tier 1 · Navigation & List Rail (`Z1-Rail`)** | Persistent navigation & selectable index rail | `--md-sys-color-surface-sidebar` (`--sidebar`) / `.ch-rail` | `#FFFFFF` | `#1B1C1E` | `18px` (`--md-sys-shape-corner-lg`) or `14px` rail · `--md-sys-elevation-sidebar` | Detached left sidebar, Data Channels `.ch-rail` (`238px`), session/item index lists |
| **Tier 2 · Elevated Detail & Reading Card (`Z1-Card`)** | Primary foreground reading, inspection, and action container | `--md-sys-color-surface-card` (`--card`) / `.md-surface-card` | `#FFFFFF` | `#1E1F20` | `14px` (`--md-sys-shape-corner-md`) · `1px solid var(--md-sys-color-card-border)` · `--md-sys-card-highlight, --md-sys-elevation-1` | Today Feed cards, Channel detail panes, `.md-prose.carded`, Knowledge cards, Vault record detail |

### Supporting Utility & Overlay Layers

| Layer | Surface Token | Light | Dark | Allowed Use ONLY |
| :--- | :--- | :--- | :--- | :--- |
| **Inset Subtle Well** | `--md-sys-color-surface-container` (`--card-2`) | `#F7F7F8` | `#1A1B1D` | Fenced code blocks (`.md-code-block`), YAML frontmatter strips (`.md-frontmatter`), Markdown `blockquote`, zebra table striping |
| **Control Track / Table Header** | `--md-sys-color-surface-container-high` (`--seg-track`) | `#EBEBED` | `#27282A` | Segmented control track (`.md-seg`), `th` table headers, off-state switches |
| **Rail Hover / Active** | `--md-sys-color-surface-rail-hover` / `--md-sys-color-surface-rail-active` | `rgba(0,0,0,0.045)` / `#E8E8EA` | `rgba(255,255,255,0.055)` / `#2D2E30` | List item hover and active selection states |
| **Floating Popover (`Z2`)** | `--md-sys-color-surface-overlay` | `#FFFFFF` | `#242528` | Context menus (`.pop-menu`), floating inspectors, toasts (`--md-sys-elevation-2`) |
| **Modal / Command Palette (`Z3`)** | `--md-sys-color-surface-overlay` + `--md-sys-color-scrim` | `#FFFFFF` + `rgba(0,0,0,0.44)` | `#242528` + `rgba(0,0,0,0.62)` | `⌘K` palette, confirmation modals (`--md-sys-shape-corner-xl: 22px`, `--md-sys-elevation-3`) |

---

## 3. Monochrome Ink & Restrained Semantic Accent Policy

### 3.1 Achromatic Primary Grammar

Primary actions and active navigation states are **strictly monochrome**, matching macOS & neutral M3 restraint:

| Role | Token | Light | Dark |
| :--- | :--- | :--- | :--- |
| Primary Ink | `--md-sys-color-on-surface` (`--fg`) | `#1F1F1F` | `#E3E3E3` |
| Secondary Body Ink | `--md-sys-color-on-surface-variant` (`--fg-2`) | `#444746` | `#B4B6B8` |
| Muted Metadata Ink | `--md-sys-color-on-surface-muted` (`--muted`) | `#747775` | `#8E918F` |
| Faint Decorative / Placeholder Ink | `--md-sys-color-on-surface-faint` (`--faint`) | `#9AA0A6` | `#676A6C` |
| Primary CTA Fill / Label | `--md-sys-color-primary` / `--md-sys-color-on-primary` | `#1F1F1F` / `#FFFFFF` | `#E3E3E3` / `#131314` |
| Tonal Secondary Button Fill | `--md-sys-color-tonal-btn` | `#EBEBED` | `#2B2C2F` |
| Hairline Divider / Card Border | `--md-sys-color-outline-variant` / `--md-sys-color-card-border` | `rgba(0,0,0,0.075)` / `rgba(0,0,0,0.065)` | `rgba(255,255,255,0.075)` / `rgba(255,255,255,0.075)` |

### 3.2 Strict Brand Accent Budget

`--md-sys-color-accent` (`#1A73E8` Light / `#8AB4F8` Dark) and `--md-sys-color-accent-container` (`#EBF2FE` Light / `#1C2738` Dark) are restricted to **four surfaces only**:

1. Keyboard focus rings (`--md-sys-focus-ring`, `button:focus-visible`).
2. Inline prose hyperlinks and expand links (`.md-prose a`, `.hb-fcard-expand`).
3. Explicit AI / Memory synthesis affordances (e.g., sparkle indicator).
4. Active selection paths and highlighted nodes inside SVG Memory/Knowledge Graphs.

> **Native Convergence Note**: `MenuBarPalette` in `native/RawMemoryApp/Sources/RawMemoryApp/MenuBarView.swift` currently defines an Indigo accent (`#4F46E5` / `#818CF8`), whereas `VaultPanelPalette` and `workbench.css` already use the neutral-plus-blue token palette. Native menu-bar refactors (see `docs/rfc/RFC-003-liquid-glass-capsules.md`) MUST converge onto this monochrome + restrained blue accent scale.

### 3.3 Desaturated Semantic Status Tokens

Color carries **strict semantic meaning only** — never decoration:

| Meaning | Foreground Token | Container Token | Light (`fg` / `bg`) | Dark (`fg` / `bg`) |
| :--- | :--- | :--- | :--- | :--- |
| Healthy / Shareable / Verified | `--md-sys-color-ok` (`--green`) | `--md-sys-color-ok-container` (`--green-soft`) | `#18794E` / `#EBF6F0` | `#81C995` / `#1A2B22` |
| Caution / Paused / Pending | `--md-sys-color-warn` (`--amber`) | `--md-sys-color-warn-container` (`--amber-soft`) | `#9A5B13` / `#FBF3E4` | `#F6C873` / `#2D2518` |
| Error / Destructive / Blocked | `--md-sys-color-error` (`--red`) | `--md-sys-color-error-container` (`--red-soft`) | `#B42318` / `#FDF2F2` | `#F28B82` / `#331E20` |

Auxiliary palette aliases (`--sky`, `--rose`, `--violet`, `--teal`) are allowed **only** for syntax highlighting tokens (`.md-hl-*`) and multi-cluster graph encoding — never for channel header pills, list row icons, or generic tags.

---

## 4. Explicit Anti-Pattern Bans (Review Gate)

Every UI PR or agent change MUST pass these hard bans:

1. **ZERO Left-Vertical Accent Stripe Decoration**:
   - Do **not** add `border-left: 3px/4px solid <color>` onto cards, list rows, channel banners, feed items, or alerts to simulate hierarchy or status.
   - *Only permitted exceptions*: standard editorial Markdown `blockquote` (neutral `var(--md-sys-color-outline)`), GitHub-style `.md-callout` inside `.md-prose`, and `1px solid var(--line-2)` inter-column stat dividers (`.stat-cell + .stat-cell`).
2. **ZERO Rainbow Badge / Chip Spam**:
   - Cap each card header or list row to **at most 2** quiet chips (e.g., 1 verification/privacy indicator + 1 muted kind or count chip).
   - Default metadata tags to neutral `--pill` + `--muted`; never render 3+ competing colored pills on one row.
3. **ZERO Hardcoded Hex / RGB Colors in Component Rules**:
   - Component selectors MUST reference `--md-sys-*` (or documented semantic aliases `--bg`, `--card`, `--fg`, `--fg-2`, `--muted`, `--line`, `--accent`, `--green`, `--amber`, `--red`).
   - Literal `#RRGGBB` / `rgba(...)` color declarations are permitted **only** inside the `:root` / `[data-theme]` token blocks at the top of `workbench.css` (and the native palette structs in Swift).
4. **ZERO Double-Nested Gray Boxes (Card-in-Card Nesting)**:
   - Elevated `.md-surface-card` containers sit directly on `Z0` Canvas (`--bg`).
   - Inside an elevated card, separate sections with `1px solid var(--line-2)` hairlines and generous vertical rhythm — never wrap another shadowed card inside a card (follow the `.feed-expand .md-prose.carded` reset rule that strips border/shadow/padding when embedded inside an already elevated card).
5. **ZERO Ad-Hoc Button / Control Geometry**:
   - Use strictly the standardized **4-Type Control Grammar** from `workbench.css`:
     1. `.md-seg` / `.md-seg-btn` (`height: 32px`, `radius: 10px`) — mutually exclusive mode/range/view switches only.
     2. `.md-switch-wrap` / `.md-switch` (boolean toggle) and `.md-chip` (`height: 28px`, `radius: 8px`) — filters only.
     3. `.md-btn` (`--filled`, `--tonal`, `--outlined`, `--text`, `--compact`, pill `9999px`) — actions.
     4. `.md-btn--danger` / `.md-icon-btn` — isolated destructive or icon-only controls.
6. **ZERO Bloated Multi-Row Topbars**:
   - Global header remains a compact single-row `54px` bar (`.topbar`) with frameless centered navigation. Never stack secondary KPI bars or search boxes on top of the main content viewport unless owned by the view's rail.

---

## 5. Light & Dark Parity and WCAG AA Contrast Floors

Both system preference (`@media (prefers-color-scheme: dark)` via `:root:not([data-theme="light"])`) and manual override (`:root[data-theme="dark"]` / `:root[data-theme="light"]`) MUST expose identical semantic token keys with zero unstyled gaps.

### 5.1 Verified WCAG 2.1 Contrast Table (`workbench.css` Tokens)

| Token Pair (Foreground / Background) | Light Ratio | Dark Ratio | Floor & Allowed Usage |
| :--- | ---: | ---: | :--- |
| `--md-sys-color-on-surface` / `surface-card` | **16.48:1** | **12.86:1** | AAA · Primary headings, body prose, active labels |
| `--md-sys-color-on-surface` / `surface-base` | **15.00:1** | **14.47:1** | AAA · Canvas-level titles & lead headers |
| `--md-sys-color-on-surface-variant` / `surface-card` | **9.39:1** | **8.12:1** | AAA · Secondary body prose, compact Markdown, subtitles |
| `--md-sys-color-on-surface-variant` / `surface-base` | **8.55:1** | **9.13:1** | AAA · Canvas-level secondary metadata & descriptions |
| `--md-sys-color-on-surface-muted` / `surface-card` | **4.53:1** | **5.19:1** | **AA Pass** · Card timestamps, counts, helper hints |
| `--md-sys-color-on-surface-muted` / `surface-base` | **4.12:1** | **5.83:1** | **Guardrail**: Below 4.5:1 in Light on `Z0` Canvas; use `on-surface-variant` on Light Canvas or keep muted metadata inside `surface-card` |
| `--md-sys-color-on-surface-faint` / `surface-card` | **2.64:1** | **3.03:1** | **Non-text / Disabled ONLY**: Banned for readable prose, active labels, or critical timestamps |
| `--md-sys-color-accent` / `surface-card` | **4.51:1** | **7.83:1** | **AA Pass** · Prose links, inline expand triggers |
| `--md-sys-color-accent` / `accent-container` | **4.00:1** | **7.13:1** | **Guardrail**: In Light mode use `>= 14px bold` or pair `on-surface` text inside `accent-container` pills |
| `--md-sys-color-ok` / `ok-container` | **4.89:1** | **7.59:1** | **AA Pass** · Verified / shareable badges |
| `--md-sys-color-warn` / `warn-container` | **4.91:1** | **9.66:1** | **AA Pass** · Pending / paused badges |
| `--md-sys-color-error` / `error-container` | **6.00:1** | **6.52:1** | **AA Pass** · Error / destructive badges |

### 5.2 Contrast Enforcement Rules

- **Normal text (`< 18px` regular or `< 14px` bold)**: Minimum **4.5:1** contrast against its actual rendered backdrop.
- **Large headings & active UI icons / focus indicators**: Minimum **3.0:1**.
- **Native translucent surfaces** (`VaultApprovalPanelView`, future Liquid Glass capsules): Must maintain **>= 7.0:1** for primary ink and **>= 4.5:1** for secondary ink over worst-case pure white, pure black, and dense-text wallpapers, and fall back immediately to opaque surfaces when `accessibilityDisplayShouldReduceTransparency` is enabled (see `docs/rfc/RFC-003-liquid-glass-capsules.md`).

---

## 6. Typography & Markdown Reading Density (`.md-prose` vs `.md-prose--compact`)

Raw Memory renders human-authored and curated Markdown through two intentional density profiles defined in `workbench.css` (`REC-284`):

| Dimension | Editorial Reading (`.md-prose` / `.md-prose.carded`) | Compact Card Mode (`.md-prose.md-prose--compact`) |
| :--- | :--- | :--- |
| **Target Surfaces** | Full Knowledge documents, Obsidian/Markdown notes, Browser Markdown reader view, Skills previews | Today Feed cards (`.hb-fcard-body`), `⌘K` preview pane (`.cmdk-preview-body`), Project Dossiers (`.prof-summary`), evidence quotes |
| **Base Size & Line Height** | `14px` / `1.74` (`color: var(--fg)`) | `13px` / `1.62` (`color: var(--fg-2)`) |
| **Heading Scale (`h1`/`h2`/`h3`)** | `19.5px` / `16px` / `14.5px` | `15px` / `14px` / `13.2px` |
| **Paragraph & List Rhythm** | `p` bottom `10px`; `li` `margin: 3.5px 0`, `line-height: 1.66` | `p` bottom `6px`; `li` `margin: 2px 0`, `line-height: 1.56` |
| **Measure & Card Padding** | Max reading width `820px`; `.carded` padding `20px 24px` | Full inner card width; `.is-clamped` caps at `210px` with a `44px` fade gradient into `--md-sys-color-surface-card` |
| **Code & Tables** | `12.2px` / `1.58` monospace with language header & copy button (`.md-code-block`); `12.5px` GFM tables inside `.md-table-wrap` | `11.6px` / `1.50` compact code blocks; `12px` tables (`5px 9px` cell padding) |
| **Frontmatter** | Collapsible `<details class="md-frontmatter">` summary strip with compact key chips | Stripped from plain list snippets; rendered only in expanded detail view |

**List Preview Hygiene**: Rail snippets and feed summaries MUST strip raw Markdown syntax (`#`, `**`, fenced ticks, YAML frontmatter) before truncation so list rows read as clean plain prose.

---

## 7. Voice Transcript Click-to-Seek Reading Ergonomics (`REC-277` · `REC-288`)

Grounded in the existing voice reading stream (`channels.js` `.ch-reading-card.ch-voice-stream` + `.ch-voice-para-row` + `.ch-voice-ts`), voice detail views follow calm reading-first ergonomics:

1. **Single-Column Reading Flow**: Keep `.ch-voice-stream` inside a single `Z1-Card` (`max-width: 820px`) with monospaced left-aligned timestamps (`.ch-voice-ts.mono`, `font-variant-numeric: tabular-nums`) paired beside readable transcript paragraphs (`.ch-voice-para`).
2. **Click-to-Seek Without Breaking Text Selection**:
   - Clicking any timestamp (`.ch-voice-ts`) immediately seeks the local audio element to `span.start` seconds and plays.
   - Clicking a paragraph row (`.ch-voice-para-row`) seeks to `span.start` **only when `window.getSelection().toString().trim() === ""`**, preserving effortless verbatim quote copying.
   - Keyboard accessibility: timestamp triggers are semantic `<button type="button">` elements with `aria-label="跳转到 MM:SS 播放"`.
3. **Restrained Active-Playback State**:
   - Highlight the active playing paragraph using a subtle neutral or soft accent surface fill (`--md-sys-color-surface-rail-hover` or `color-mix(in srgb, var(--accent-soft) 45%, transparent)`) and bolded timestamp — **never** a colored left-vertical border or high-saturation yellow mark.
   - Auto-scroll keeps the active paragraph smoothly in view only while the user is not manually scrolling or selecting text.
4. **Compact Docked Audio Bar**:
   - Place a slim single-row playback control bar above `.ch-voice-stream` (Play/Pause button, `MM:SS / MM:SS` monospaced readout, accessible range scrubber, and compact playback speed toggle `1.0× / 1.25× / 1.5× / 2.0×`).
   - Keep raw machine ASR backups tucked inside `<details class="ch-asr-backup">` (collapsed by default) once owner-verified, maintaining immutable L0 auditability without visual clutter.

---

## 8. Read-Only Local Markdown Mount Mental Model (`REC-280` · `REC-288`)

Grounded in `packages/hub/src/context_hub/knowledge_vault.py` (`@ext/<mount_id>/...`, `"read_only": true`) and `packages/eval/src/context_eval/workbench_assets/knowledge.js`:

1. **Read-Only Mount by Reference**: Mounted external folders and Obsidian vaults are strictly **read-only** (`read_only: true`). Raw Memory indexes, reads, and visualizes them without ever silently editing, reorganizing, or deleting user files on disk.
2. **Display Name vs Filesystem Path Separation**:
   - The sidebar and Knowledge Atlas display only the concise **display alias** (not raw filesystem paths).
   - Renaming a mounted folder in Raw Memory mutates **only the local mount alias metadata** — it NEVER renames directories or `.md` files on disk.
3. **Clean Handoff to Source Editor**:
   - Editing an external Markdown note delegates explicitly to the user's preferred app (`data-open-mode="obsidian"` / `"default"` / `"reveal"` in Finder). Raw Memory does not compete as a full Markdown IDE.
4. **Low-Pressure Serendipitous Rediscovery**:
   - Any future resurfacing of older verified knowledge cards or durable memories (e.g., an opt-in "Random Walk" / gentle rediscovery shelf) MUST remain strictly non-intrusive: zero streak counters, zero overdue red badges, zero forced spaced-repetition queues.

---

## 9. Strict AGPL-3.0 Isolation & Product Scope Policy (`REC-288`)

During ecosystem research (including `joeseesun/sip`, licensed under **`AGPL-3.0-only`**), Raw Memory enforces an absolute legal and architectural boundary:

1. **Zero AGPL-3.0 Code Copying**:
   - Never copy, port, translate, vendor, or derive any source code, SQL schemas, Swift/Rust modules, stylesheets, or assets from `AGPL-3.0` repositories into Raw Memory (`packages/`, `native/RawMemoryApp/`, `workbench_assets/`, `extensions/`).
   - Every visual rule in this `DESIGN.md` is authored independently on top of Raw Memory's own M3 token architecture (`workbench.css`).
2. **External `.rmplugin` Bridge Only**:
   - Any future integration with third-party local reading/podcast/highlight applications MUST live strictly outside core as an independent external connector plugin (`.rmplugin`, conforming to `docs/PLUGIN_SDK.md`), running in an isolated process and pushing normalized events solely via `POST /api/v2/events/batch` (reading user-exported Markdown or documented local read-only interfaces).
   - All newly ingested external connector content MUST inherit Raw Memory's fail-closed **`local_only`** default privacy tier until explicitly allowed by the owner.
3. **Product Scope Discipline**:
   - Raw Memory will **not** build an RSS reader, EPUB/PDF viewer, or podcast player. It remains focused on local-first multi-source context capture, privacy governance, encrypted Vault isolation, and cross-Agent memory consumption.

## 10. Reviewing a Workbench change in context (REC-325)

Compare the same task at desktop and narrow widths. Use the spacing of a
neighboring control in the same role. In the memory header, for example,
the project picker and archive action form one group (4 px). Use the
existing header gaps (8 px between rows, 14 px between groups) to separate
the group from search and the lens switcher. Let the group wrap when the
window narrows. These values describe that header, not a new global scale.

| User question | What to show | Regression to catch |
| --- | --- | --- |
| Which project am I looking at? | The selected value in Memory and the active scope in navigation. Use the local title style and normal text color for the name. | The selection silently filters the next task, or a long name hides the reset. |
| Was anything captured? | Put the observation period beside the counts. Explain each gap with text, with semantic color as a second cue. | A failed read looks like zero activity, or an enabled switch implies granted access. |
| Where did my work go? | For long settings, preserve a short route back. Keep the working controls reachable with the keyboard. | Status, retry and empty results look identical, or returning drops the current task. |

Read the same content in light and dark themes. Use the existing semantic
foreground and surface tokens. Compare the original action and the return
path with an empty list, partial data, and a realistic amount of text.
