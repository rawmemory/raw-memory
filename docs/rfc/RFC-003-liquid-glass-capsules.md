# RFC-003: Detached Floating Liquid Glass Capsule Stack for `Raw Memory.app` (`REC-289`)

- **Status**: Proposed (Design & Engineering Evaluation — awaiting owner sign-off)
- **Linear Issue**: `REC-289` (linked to `REC-281` Vault Approval Panel redesign & `DESIGN.md`)
- **Affected Surface**: `native/RawMemoryApp/Sources/RawMemoryApp/` (`App.swift`, `MenuBarView.swift`, `VaultApprovalManager.swift`, `AppState.swift`)
- **Deployment Target**: `macOS 14.0+` (`native/RawMemoryApp/Package.swift`, `swift-tools-version: 5.9`), forward-compatible with `macOS 26+` Liquid Glass SDK

---

## 1. Summary & Design Motivation

`Raw Memory.app` currently exposes two native floating surfaces:

1. **Menu Bar Popover (`App.swift` + `MenuBarView.swift`)**: Hosted via SwiftUI `MenuBarExtra(...).menuBarExtraStyle(.window)` as a single `320pt`-wide solid-background rectangle (`MenuBarPalette.canvas`: `#F7F7F9` Light / `#18181C` Dark) packing 6–9 tightly stacked cards (Hero Header, Release Update Banner, Pending Vault Notice, Privacy Kill Switch, Vault Status Strip, Collector Health Card, Agent MCP Card, Resource Card, Recent Capture Tape, Conditional Attention Notice, and Footer) inside one unified outer box.
2. **Vault Approval Panel & HUD (`VaultApprovalManager.swift`)**: Already hosted via standalone transparent non-activating `NSPanel` windows (`VaultApprovalPanel` at `388pt` wide and `VaultApprovalHudView` capsule HUD) using REC-281 Plan A's translucent glass surface (`.regularMaterial` + `VaultPanelPalette.glassTint` + `1pt` top-specular `LinearGradient` stroke).

This RFC evaluates adopting an **Offloop-inspired Detached Floating Liquid Glass Capsule Stack** across these two surfaces:
- Removing the heavy single rectangular outer shell from the menu bar popover in favor of **transparent-backed, independently floating glass capsules** separated by `6–8pt` of live desktop pass-through.
- Standardizing a single native glass surface modifier with `0.5pt` (1px @ 2x) specular highlight borders, zero nested card-in-card gray boxes, and strict `macOS 26+` → `macOS 14–15` → `Reduce Transparency` fallbacks.
- Sequencing rollout cleanly by proving the glass primitives inside `VaultApprovalManager.swift` **first**, before migrating `MenuBarView.swift` off `.menuBarExtraStyle(.window)`.

---

## 2. Audit of Current Native Implementation

| Component | Current File & Mechanism | Current Strengths | Current Gaps / Constraints |
| :--- | :--- | :--- | :--- |
| **Menu Bar Host** | `App.swift:66-73` (`MenuBarExtra` + `.menuBarExtraStyle(.window)`) | Zero AppKit boilerplate; automatic status-bar anchoring; invokes `MenuBarView.onAppear/onDisappear` → `state.setPopoverVisible(...)`. | System wraps `.menuBarExtraStyle(.window)` in a unified opaque/popover chrome — **cannot render transparent empty gaps between detached capsules**. |
| **Menu Bar Content** | `MenuBarView.swift:6-1170` (`MenuBarPalette`, `MenuBarView`, `width: 320`) | Comprehensive local health & Vault controls (`blindDelegateArmed`, `lockVault(fullLock: true)`, `enableBlindDelegate`, privacy pause, MCP handshake, resource breakdown). | Dense monolithic frame (`6+` inner cards + 0.75pt strokes inside solid canvas); accent uses Indigo (`#4F46E5`/`#818CF8`), diverging from `DESIGN.md` monochrome + `#1A73E8`/`#8AB4F8`. |
| **Vault Approval Sheet** | `VaultApprovalManager.swift:957-1010`, `1480-1715` (`VaultApprovalPanel: NSPanel`, `VaultApprovalPanelView`) | **Already a transparent non-activating `NSPanel`** (`isOpaque = false`, `backgroundColor = .clear`, `level = .floating`, `collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .transient, .ignoresCycle]`, focus restoration via `previousFrontmostApp`). | Uses `.regularMaterial` + `1pt` stroke without `@available(macOS 26.0, *)` `glassEffect` upgrade or explicit `accessibilityReduceTransparency` opaque fallback. |
| **Vault Approval HUD** | `VaultApprovalManager.swift:1073-1114`, `2510-2561` (`VaultApprovalHudView`) | Already a detached borderless translucent Capsule (`ignoresMouseEvents = true`, `backgroundColor = .clear`). | Same material/accessibility unification opportunity as `VaultApprovalPanelView`. |
| **Edit Menu & Guards** | `App.swift:39-57` (`installStandardEditMenuIfNeeded`) + `tests/test_engineering_guards.py` | Preserves `⌘C/⌘V/⌘X/⌘A/⌘Z` in `LSUIElement` mode; guards verify `LAContext`, `touchIDAuthenticationAllowableReuseDuration = 0`, Keychain flags, and Vault menu bar actions. | Any migration MUST keep all guarded identifiers and behavior intact (`blindDelegateArmed`, `lockVault(fullLock: true)`, `enableBlindDelegate(passphrase: nil)`). |

---

## 3. Exact 5-Capsule Stack Mapping (`Raw Memory.app` Menu Bar)

The detached stack sits inside a transparent `332pt`-wide container (`width: 320pt` capsules + `6pt` horizontal shadow breathing room, `7pt` vertical inter-capsule gap) with **one clear responsibility per capsule** and **zero nested boxes**:

| # | Capsule | Visibility Rule | Mapped `AppState` / `VaultApprovalCoordinator` Data | Controls & Disclosure |
| :--- | :--- | :--- | :--- | :--- |
| **1** | **Engine & Privacy Capsule** | **Always visible** | `engineOnline`, `overallStatusColor`, `headerSubtitle`, `isPrivacyPaused`, `pausedUntil`, `isSyncing`, `pulse.vault.{initialized,unlocked,blindDelegateArmed}` | Top row: Brand badge + status dot, `Raw Memory` + concise health subtitle, sync icon button, achromatic primary pill (`工作台` / `重启`), compact `⋯` gear menu (`登录时自动启动`, `系统权限…`, `反馈`, `退出`). Bottom hairline divider: inline `隐私暂停` (`15m / 30m / 1h` or `立即恢复`) + compact Vault lock/Touch ID/blind-delegate toggle when initialized. |
| **2** | **Active Agents & Pulse Capsule** | **Always visible** | `pulse.agents` (`connectedCount`, `clients`, `remoteEnabled`, `binaryReady`), `pulse.todayTotal`, `pulse.channels`, `pulse.pluginDaemons`, `pulse.resources` | Single quiet header (`Agent 连接` + `agentSummaryBadge` + `测握手`) + compact live collector/resource summary line (`采集全部正常 · CPU/RSS/库`) with `>` jump to Workbench or inline disclosure for per-channel / per-process details. **Subtraction**: Move the 5-row "Recent Capture Tape" behind an opt-in disclosure chevron or into Workbench Today so the default stack stays airy (`<= 440pt` tall). |
| **3** | **Pending Attention Capsule** | **Auto-hide (`0pt` when empty)** | `pendingVaultCount` (`max(vaultApprovals.pendingRequests.count, pulse.vault.pendingRequests)`), `!engineOnline`, `vaultApprovals.watcherStatus != "active"`, `stoppedDaemonsCount > 0`, `missingPermissionCount > 0` | Renders **only** when an actionable item exists, ordered by urgency: (1) Vault T2/T3 approval CTA → `vaultApprovals.showApprovalPanel()`; (2) offline engine / stopped plugin daemon / degraded watcher recovery; (3) missing optional macOS permissions → `permissions` window. Zero placeholder card when healthy. |
| **4** | **Quick Capture / Recall Input Capsule** *(Optional · Phase 3)* | **Opt-in preference** *(default off in Phase 2)* | Local loopback capture/recall endpoint (`POST /api/v2/events/batch` or `save_manual_memory` / lightweight `recall_memory` preview) | Single-row detached floating glass text field (`一句话记住… 或速查记忆`) + circular `↑` submit button. Pressing `Esc` dismisses cleanly and restores `previousFrontmostApp`. |
| **5** | **Conditional Update Pill** | **Auto-hide (`0pt` when current)** | `pulse.update.updateAvailable && !pulse.update.dismissed && !pulse.update.latestVersion.isEmpty` | Compact glass pill: `↓ v<latestVersion> 可用`, inline `[更新]` (`launchInstallerUpdateInTerminal()`), release notes link, and quiet `×` dismiss (`dismissAvailableUpdate()`). |

```mermaid
flowchart TD
    SI["NSStatusItem (Menu Bar Icon)"] --> Panel["Transparent MenuBarStackPanel (NSPanel, backgroundColor = .clear, hasShadow = false)"]
    Panel --> C1["Capsule 1 · Engine & Privacy (Always)"]
    Panel --> G1["7pt Transparent Desktop Pass-Through"]
    G1 --> C2["Capsule 2 · Active Agents & Pulse (Always)"]
    C2 --> G2["7pt Gap (only if Capsule 3 visible)"]
    G2 --> C3["Capsule 3 · Pending Attention (Auto-Hide when 0)"]
    C3 --> G3["7pt Gap (only if Capsule 4 enabled)"]
    G3 --> C4["Capsule 4 · Quick Capture / Recall Input (Opt-In · Phase 3)"]
    C4 --> G4["7pt Gap (only if Update Available)"]
    G4 --> C5["Capsule 5 · Update Pill (Auto-Hide when Current)"]
```

---

## 4. Transparent `NSPanel` Stack Architecture

### 4.1 Why `.menuBarExtraStyle(.window)` Must Be Replaced for Phase 2

SwiftUI's `.menuBarExtraStyle(.window)` embeds its `View` inside a private AppKit popover/panel whose background material and rounded frame span the entire bounding rect. Attempting to place `Color.clear` gaps inside `MenuBarExtra` still blurs the gap behind the single popover container, breaking the detached floating capsule illusion.

### 4.2 Custom `NSStatusItem` + `MenuBarStackPanel` Design

To preserve `App.swift`'s clean `LSUIElement` / `.accessory` behavior while rendering genuinely detached capsules:

1. **Panel Class (`MenuBarStackPanel: NSPanel`)**:
   - `styleMask`: `[.borderless, .nonactivatingPanel]`
   - `isOpaque = false`, `backgroundColor = .clear`, **`hasShadow = false`** on the outer `NSPanel` (critical: outer panel shadows create a ghost box around transparent gaps; instead each individual capsule renders its own crisp SwiftUI `.shadow(...)` within a `12pt` transparent padding gutter inside the hosting view).
   - `level = .statusBar` (or `.popUpMenu` above floating panels), `collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .transient, .ignoresCycle]`, `hidesOnDeactivate = false`, `isFloatingPanel = true`.
   - `override var canBecomeKey: Bool { true }` (required for keyboard accessibility, `Esc` dismissal, and Phase 3 Quick Capture input), `override var canBecomeMain: Bool { false }`.
2. **Hosting & Dynamic Resizing**:
   - Use `NSHostingController` with `sizingOptions = [.intrinsicContentSize, .preferredContentSize]` and `safeAreaRegions = []` — identical to the proven pattern already working in `VaultApprovalManager.swift:973-975`.
   - Whenever conditional capsules (Capsule 3 / Capsule 5 / collapsible resource details) toggle, re-anchor the panel's **top edge** (`maxY`) strictly beneath the status item button while clamping horizontally within `screen.visibleFrame` (handling notched MacBooks and multi-display arrangements).
3. **Lifecycle, Dismissal & AppState Parity**:
   - Clicking the `NSStatusItem` toggles panel visibility and invokes `state.setPopoverVisible(true/false)` so `AppState`'s adaptive refresh timer stays untouched.
   - Install a global mouse-down monitor (`NSEvent.addGlobalMonitorForEvents(matching: [.leftMouseDown, .rightMouseDown])`) + local `Esc` monitor while visible, and immediately remove monitors on close so zero observers leak.
   - Clicking `工作台` calls `state.requestOpenWorkbench()` (or opens the SwiftUI `"workbench"` window cleanly via an environment bridge) and dismisses the capsule stack without losing `installStandardEditMenuIfNeeded()` (`LESSONS.md` L2).
   - **Important**: Removing `MenuBarExtra` means `MenuBarIconView`'s `@Environment(\.openWindow)` observer in `App.swift:104-148` must be replaced by a dedicated invisible SwiftUI scene bridge or `NSApp.windows` / `openWindow` coordinator so first-run auto-open (`shouldAutoOpenWorkbenchOnLaunch()`) and Dock reopen (`applicationShouldHandleReopen`) continue working identically.

---

## 5. OS Material & Fallback Matrix (`macOS 26+` vs `macOS 14–15`)

`Package.swift` locks the minimum target to `.macOS(.v14)`. All native glass surfaces MUST go through a single reusable modifier (`RawGlassCapsuleSurface`) rather than duplicating material code across views:

| Runtime Environment | Surface Implementation | Specular Border | Shadow Strategy | Compilation Guard |
| :--- | :--- | :--- | :--- | :--- |
| **macOS 26+ (Standard)** | SwiftUI `GlassEffectContainer(spacing: 7)` + `.glassEffect(.regular, in: RoundedRectangle(cornerRadius: r, style: .continuous))` (`.interactive()` on clickable pills) | `0.5pt` (`1 / displayScale`) top-specular `LinearGradient` rim (`white 0.28 → 0.08` Dark / `white 0.90 → black 0.08` Light) | Native glass elevation + subtle ambient drop (`black 0.14`, `radius: 10`, `y: 4`) | `#if compiler(>=6.2)` + `if #available(macOS 26.0, *)` so older Xcode 15/16 toolchains on macOS 14–15 still compile cleanly |
| **macOS 14–15 (Fallback)** | `NSVisualEffectView` wrapper (`material: .popover` for Menu Bar capsules, `.hudWindow` for Vault Approval; `blendingMode: .behindWindow`; `state: .active`) OR SwiftUI `.ultraThinMaterial` + adaptive translucent scrim (`glassTint`: Light `white 0.70`, Dark `#1E1F20 0.64`) | `0.5pt` top-specular `LinearGradient` (`topHighlight` → `outerStroke`) | Per-capsule SwiftUI shadow (`Light: black 0.10 r=10 y=4`, `Dark: black 0.38 r=12 y=6`) | Built-in SwiftUI / AppKit APIs available since macOS 14.0 |
| **`accessibilityReduceTransparency == true`** | **Opaque solid surface** (`#FFFFFF` Light / `#1E1F20` Dark — matching `DESIGN.md` `Z1-Card`, zero backdrop blur) | Crisp `1.0pt` solid outline (`black 0.16` Light / `white 0.20` Dark) | Standard `Z2` elevation shadow | Observed via `@Environment(\.accessibilityReduceTransparency)` + `NSWorkspace.shared.accessibilityDisplayShouldReduceTransparency` |
| **`colorSchemeContrast == .increased`** | Increase scrim opacity `+0.14` (or switch to opaque) and raise border stroke to `1.0pt` | `1.0pt` high-contrast outline (`black 0.28` Light / `white 0.34` Dark) | Reduced blur spread to keep crisp edges | `@Environment(\.colorSchemeContrast)` |

> **Vault Security Frost Floor**: `VaultApprovalPanelView` displays security-critical domain targets (`displayOriginHost`), requested fields, and irreversible consent actions. Even on macOS 26+, it MUST use `.regular` glass (never `.clear`) with an enforced translucent scrim floor (`>= 0.72` opacity on macOS 14–15) so hostile or high-contrast webpage content behind the floating sheet can never visually obscure or spoof the requested origin or field list.

---

## 6. Accessibility, Contrast Budgets & Wallpaper Stress Matrix

Before any capsule view ships, it MUST pass visual and programmatic verification across **all 8 combinations** (Light/Dark × 4 backdrops) plus Reduce Transparency:

| Backdrop Stress Case | Primary Ink Floor | Secondary Ink Floor | Failure Mode to Guard Against | Mitigation |
| :--- | ---: | ---: | :--- | :--- |
| **1. Pure White (`#FFFFFF`)** | `>= 7.0:1` | `>= 4.5:1` | Dark-mode ultra-thin glass washes out into pale gray; white text becomes unreadable. | Layering macOS dark material (`.hudWindow`/`.popover`) + `#1E1F20` scrim so effective composite darkening reaches `>= 0.82` keeps worst-case background `<= #474748` over `#FFFFFF` (`#E3E3E3` primary ink = `7.23:1`, `#B4B6B8` secondary = `4.56:1`). |
| **2. Pure Black (`#000000`)** | `>= 7.0:1` | `>= 4.5:1` | Light-mode ultra-thin glass darkens over dark terminals; dark ink loses crispness. | Light-mode material + `#FFFFFF` scrim floor `>= 0.72` keeps worst-case composite background `>= #B8B8B8` over `#000000` (`#1F1F1F` primary ink = `8.31:1`, `#444746` secondary = `4.74:1`). |
| **3. High-Frequency Monospace Code** | `>= 7.0:1` | `>= 4.5:1` | Underlying code lines bleed through thin glass and visually collide with capsule labels. | Behind-window blur (`NSVisualEffectView` / `.regular` glass) + scrim opacity `>= 0.68` eliminates character-edge bleed. |
| **4. Saturated Neon / Red / Green Wallpaper** | `>= 7.0:1` | `>= 4.5:1` | Color tint shifts semantic dots (`emerald` / `amber` / `danger`) and blurs status meaning. | Desaturate glass tint toward neutral white/charcoal + pair every status dot with an explicit text label (never color-only status). |
| **5. Reduce Transparency + Increase Contrast** | `>= 10.0:1` | `>= 7.0:1` | Relying on glass edges without solid fallback makes capsules invisible against matching backgrounds. | Immediate switch to opaque `#FFFFFF` / `#1E1F20` + `1.0pt` solid border (`DESIGN.md` `Z1-Card` parity). |

### Display Scale & Keyboard/VoiceOver Requirements
- **Retina vs 1x External Displays**: Compute specular hairline width as `max(0.5, 1.0 / displayScale)` (`0.5pt` = 1 physical pixel on 2x Retina; `1.0pt` on 1x displays so borders never vanish).
- **Keyboard & VoiceOver**: Every capsule exposes an explicit `.accessibilityElement(children: .contain)` group label (`引擎与隐私`, `Agent 与采集状态`, `待处理提醒`, `版本更新`); `Tab` / `Shift+Tab` traverses controls cleanly and `Esc` dismisses the stack.

---

## 7. Phased Rollout Plan

### Phase 1 · `VaultApprovalManager.swift` First (Recommended Immediate Proving Ground — Links `REC-281`)
- **Why First**: `VaultApprovalManager.swift` already owns a standalone transparent `NSPanel` (`VaultApprovalPanel` + `VaultApprovalHudView`), has zero `MenuBarExtra` migration risk, and directly serves `REC-281` visual polish.
- **Concrete Scope**:
  1. Extract a shared `GlassSurface.swift` helper (`RawGlassCapsuleSurface` + `VisualEffectBackground` + `accessibilityReduceTransparency` & `colorSchemeContrast` handling + `#if compiler(>=6.2)` `@available(macOS 26.0, *)` `glassEffect` path).
  2. Apply `RawGlassCapsuleSurface` to `VaultApprovalPanelView` (with the security frost floor) and `VaultApprovalHudView`, upgrading borders to `0.5pt` Retina specular strokes.
  3. Run visual stress checks across bright/dark/code wallpapers and Reduce Transparency; verify `SIGN_IDENTITY="-" bash native/RawMemoryApp/scripts/build_app.sh` and `tests/test_engineering_guards.py`.

### Phase 2 · `MenuBarView.swift` & `App.swift` Detached Capsule Stack Migration
- **Concrete Scope**:
  1. Implement `MenuBarStackPanelController` (`NSStatusItem` + transparent `NSPanel` with `hasShadow = false`) alongside a clean `RAWMEMORY_LEGACY_MENUBAR=1` fallback flag for one release cycle.
  2. Refactor `MenuBarView.swift` into Capsules **1, 2, 3, and 5**, removing the outer solid canvas frame, trimming the default Recent Capture Tape into an optional disclosure, and converging `MenuBarPalette` accent colors with `DESIGN.md` (`#1A73E8`/`#8AB4F8` + achromatic primary CTA).
  3. Preserve every `AppState` & Vault guard invariant (`setPopoverVisible`, `blindDelegateArmed`, `lockVault(fullLock: true)`, `enableBlindDelegate(passphrase: nil)`, `installStandardEditMenuIfNeeded`, multi-monitor clamping, sleep/wake recovery).

### Phase 3 · Opt-In Capsule 4 (Quick Capture / Recall Floating Input)
- **Concrete Scope**:
  1. Ship behind an explicit opt-in preference (`菜单栏快捷输入胶囊`, default `false`).
  2. Support two crisp intents: quick manual memory note (`记住 …`) and instant compact recall preview, reusing existing local loopback APIs with full `previousFrontmostApp` focus restoration and Edit-menu `⌘C/⌘V` support.

---

## 8. Open Decisions for Owner Sign-Off (`REC-289`)

1. **Approve Phase 1-first sequence**: Confirm proving `RawGlassCapsuleSurface` inside `VaultApprovalManager.swift` (`REC-281`) before migrating `MenuBarExtra` → `NSStatusItem + NSPanel`?
2. **Default Capsule Set for Phase 2**: Confirm shipping **Capsules 1, 2, 3, 5** by default (folding the Recent Capture Tape behind a toggle) and keeping **Capsule 4 (Quick Capture/Recall input)** as an opt-in Phase 3 feature?
3. **Palette Convergence**: Confirm aligning `MenuBarPalette`'s legacy Indigo (`#4F46E5`) onto `DESIGN.md`'s neutral monochrome + restrained blue (`#1A73E8`/`#8AB4F8`) during Phase 2?
