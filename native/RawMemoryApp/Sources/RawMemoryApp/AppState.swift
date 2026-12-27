import AppKit
import Darwin
import Foundation
import ServiceManagement
import SwiftUI

@MainActor
final class AppState: ObservableObject {
    @Published private(set) var showWelcome = EngineManager.isStandalone
    @Published private(set) var standalonePortBusy = false
    @Published private(set) var collectionEnabled: Bool = !EngineManager.isStandalone
    @Published var engineOnline: Bool = false
    @Published var engineHostMode: String = "unknown"
    @Published var permissions: PermissionStatus = PermissionStatus()
    @Published var counts: ChannelCountsSummary = ChannelCountsSummary()
    @Published var pulse: MenuBarPulse = MenuBarPulse()
    @Published private var lastCaptureCheck: CaptureAlertSummary?
    private var captureCheckedAt: Date?
    private var captureGeneration = 0

    var captureCheck: CaptureAlertSummary? {
        guard engineOnline, collectionEnabled, !isPrivacyPaused, !isStandaloneEngineBlocked,
              !isAnySleepActive, !isShuttingDown,
              let result = lastCaptureCheck, result.isFresh(at: Date())
        else { return nil }
        return result
    }

    private func resetCaptureCheck() {
        captureGeneration &+= 1
        lastCaptureCheck = nil
        captureCheckedAt = nil
    }

    // Piggyback on the serialized refresh cycle. Never wake a sleeping Mac or
    // turn a missing check on an older local engine into an engine restart.
    private func refreshCaptureCheck() async {
        guard engineOnline, collectionEnabled, !isPrivacyPaused, !isStandaloneEngineBlocked,
              !isAnySleepActive, !isShuttingDown, !Task.isCancelled else { return }
        let interval: TimeInterval = isPopoverVisible ? 30 : 55
        if let previous = captureCheckedAt, (0..<interval).contains(Date().timeIntervalSince(previous)) {
            return
        }
        let generation = captureGeneration
        captureCheckedAt = Date()
        let summary = await engine.fetchCaptureAlerts()
        guard generation == captureGeneration, !Task.isCancelled, !isShuttingDown,
              !isPrivacyPaused, !isAnySleepActive, !isStandaloneEngineBlocked else { return }
        lastCaptureCheck = summary
    }
    @Published var collectorProcessRunning: Bool = false
    @Published var launchAtLogin: Bool = false
    @Published var pausedUntil: Date? = nil
    @Published var statusNote: String = "正在连接本地 Raw Memory 引擎…"
    @Published var sessionCapturedCount: Int = 0
    @Published var isSyncing: Bool = false
    @Published var isRestartingEngine: Bool = false
    @Published var isTestingMCP: Bool = false
    @Published var lastMCPTest: AgentHandshakeResult? = nil
    @Published var lowPowerMode: Bool = ProcessInfo.processInfo.isLowPowerModeEnabled
    @Published var busyPluginIds: Set<String> = []
    @Published var openWorkbenchRequestCount: Int = 0
    @Published var isCheckingUpdate: Bool = false
    @Published var updateCheckNotice: String? = nil

    private var updateNoticeClearTask: Task<Void, Never>? = nil

    private static let didAutoOpenFirstRunKey = "rawmemory.didAutoOpenFirstRunWorkbench"
    private static let periodicCalendarSyncInterval: TimeInterval = 30 * 60

    let engine: EngineManager
    let vaultApprovals: VaultApprovalCoordinator
    private(set) var calendarSensor: NativeCalendarSensor!
    private var focusSensor: NativeFocusSensor?
    private var refreshTimer: Timer?
    private var powerModeObserver: NSObjectProtocol?
    private var workspaceObservers: [NSObjectProtocol] = []
    private var isPopoverVisible: Bool = false
    private var isScreenAsleep: Bool = false
    private var isSystemAsleep: Bool = false
    private var pendingWakeTask: Task<Void, Never>?
    private var activeRefreshTask: Task<Void, Never>?
    private var pendingFullRefresh: Bool = false
    private var refreshEpoch: Int = 0
    private var isPermissionCheckInFlight: Bool = false
    private var permissionCheckSeq: Int = 0
    private var appliedPermissionSeq: Int = 0
    private var lastPeriodicCalendarSyncAt: Date? = nil
    private var isPeriodicCalendarSyncInFlight: Bool = false
    private var periodicCalendarSyncTask: Task<Void, Never>? = nil
    private var activeCalendarSyncTask: Task<CalendarSyncResult, Never>? = nil
    private var activeCalendarSyncInteractive: Bool = false
    private var activeCalendarSyncSeq: Int = 0
    private var bootstrapTask: Task<Void, Never>? = nil
    private var restartEngineTask: Task<Void, Never>? = nil
    private var didBootstrap: Bool = false
    private var isShuttingDown: Bool = false
    private var consecutiveHealthFailures: Int = 0

    private var pauseFileURL: URL {
        engine.dataDir.appendingPathComponent("privacy_pause.json")
    }

    init() {
        let eng = EngineManager()
        self.engine = eng
        self.vaultApprovals = VaultApprovalCoordinator(engine: eng)
        self.calendarSensor = NativeCalendarSensor(
            engine: eng,
            isPaused: { [weak self] in self?.isPrivacyPaused ?? false }
        )
        if !showWelcome { loadPersistedPrivacyPause() }
    }

    var isPrivacyPaused: Bool {
        if let until = pausedUntil {
            return until > Date()
        }
        return false
    }

    var isAppOwnedEngine: Bool {
        engineHostMode == "app-owned" || engine.isAppOwned
    }

    var isStandaloneCollectionPaused: Bool {
        EngineManager.isStandalone && !collectionEnabled
    }

    private var isStandaloneEngineBlocked: Bool {
        EngineManager.isStandalone
            && (standalonePortBusy
                || engineHostMode == "conflict"
                || engine.hostMode == "conflict"
                || !engine.canContactWorkbench)
    }

    private func startVaultApprovalsIfAllowed() {
        guard !isShuttingDown, !isAnySleepActive, !isStandaloneEngineBlocked else { return }
        vaultApprovals.start()
    }

    private func ensureFocusSensorStartedIfAllowed() {
        guard engine.collectionEnabled, !isShuttingDown, !isStandaloneEngineBlocked else { return }
        guard focusSensor == nil else { return }
        let focus = NativeFocusSensor(
            engine: engine,
            isPaused: { [weak self] in self?.isPrivacyPaused ?? false },
            onEventsIngested: { [weak self] created in
                self?.sessionCapturedCount += created
            }
        )
        self.focusSensor = focus
        focus.start()
    }

    private func enterStandaloneConflictState() {
        resetCaptureCheck()
        standalonePortBusy = true
        engineOnline = false
        engineHostMode = "conflict"
        collectorProcessRunning = engine.isCollectorsRunning
        vaultApprovals.stop()
        focusSensor?.stop()
        focusSensor = nil
        statusNote = "本机 \(engine.port) 端口已被其他服务占用，独立版不会接管已有服务，请关闭占用端口的服务后重试"
    }

    var vaultApprovalWatcherStatus: String {
        vaultApprovals.watcherStatus
    }

    var isVaultApprovalWatcherActive: Bool {
        vaultApprovals.watcherStatus == "active"
    }

    func ensureVaultApprovalWatcherRunning(forceWake: Bool = false) {
        guard !isShuttingDown else { return }
        if isStandaloneEngineBlocked {
            vaultApprovals.stop()
            return
        }
        if forceWake && isAnySleepActive {
            handleSleepChange(screenAsleep: false, systemAsleep: false)
            return
        }
        guard !isAnySleepActive else { return }
        if forceWake {
            vaultApprovals.setSleeping(false)
        } else {
            vaultApprovals.start()
        }
    }

    func requestOpenWorkbench() {
        openWorkbenchRequestCount += 1
    }

    func shouldAutoOpenWorkbenchOnLaunch() -> Bool {
        let args = ProcessInfo.processInfo.arguments
        if args.contains("--silent") {
            return false
        }
        if showWelcome { return true }
        let defaults = UserDefaults.standard
        if args.contains("--open-workbench") {
            defaults.set(true, forKey: Self.didAutoOpenFirstRunKey)
            return true
        }
        if !defaults.bool(forKey: Self.didAutoOpenFirstRunKey) {
            defaults.set(true, forKey: Self.didAutoOpenFirstRunKey)
            return true
        }
        return false
    }

    var menuBarSubtitle: String {
        if isPrivacyPaused {
            let mins = max(1, Int(ceil((pausedUntil?.timeIntervalSinceNow ?? 0) / 60.0)))
            return "隐私暂停中（剩余 \(mins) 分钟）"
        }
        if !engineOnline {
            return "本地引擎未就绪"
        }
        let modeTag = isAppOwnedEngine ? "应用托管" : "外部服务"
        return "已入库 \(counts.total.formatted()) 条 · \(modeTag)"
    }

    func startStandaloneWorkbench(allowCollection: Bool) {
        guard showWelcome, !StandaloneSetup.mustMove else { return }
        standalonePortBusy = !StandaloneSetup.canStartWorkbench(port: engine.port)
        guard !standalonePortBusy else { return }
        collectionEnabled = allowCollection
        engine.collectionEnabled = allowCollection
        loadPersistedPrivacyPause()
        showWelcome = false
        bootstrap()
    }

    func bootstrap() {
        guard !showWelcome, !didBootstrap else { return }
        didBootstrap = true
        if engine.collectionEnabled { refreshPermissions() }
        refreshLoginState()

        // In standalone mode, defer NativeFocusSensor until our own workbench starts cleanly
        // so a TOCTOU port conflict can never post focus events to an external core service.
        if !EngineManager.isStandalone {
            ensureFocusSensorStartedIfAllowed()
        }

        bootstrapTask = Task { @MainActor [weak self] in
            guard let self else { return }
            defer { self.bootstrapTask = nil }
            let ok = await self.engine.ensureRunning(preferAppOwned: true)
            guard !Task.isCancelled, !self.isShuttingDown else { return }
            self.engineOnline = ok
            self.engineHostMode = self.engine.hostMode
            self.collectorProcessRunning = self.engine.isCollectorsRunning
            if ok {
                self.standalonePortBusy = false
                self.ensureFocusSensorStartedIfAllowed()
                self.startVaultApprovalsIfAllowed()
                self.statusNote = self.engine.isAppOwned
                    ? "Raw Memory 应用托管引擎在线 · 127.0.0.1:\(self.engine.port)"
                    : "本地引擎在线 · 127.0.0.1:\(self.engine.port)"
                await self.applyPulseRefresh()
                self.maybeRunPeriodicCalendarSync()
            } else if EngineManager.isStandalone && self.engine.hostMode == "conflict" {
                self.enterStandaloneConflictState()
            } else {
                // Start the approval watcher outside `if ok` for non-standalone builds so a cold-start
                // health timeout never leaves native Vault approval popups permanently disconnected.
                self.startVaultApprovalsIfAllowed()
                if self.engine.runtimeBin(EngineManager.isStandalone ? "python3.12" : "raw-memory-eval") != nil {
                    self.statusNote = "本地引擎启动中，正在后台持续重试连接…"
                } else {
                    self.statusNote = "未找到本地 runtime，请前往 rawmemory.app/beta 运行一键安装命令"
                }
            }
        }

        scheduleRefreshTimer()
        if powerModeObserver == nil {
            powerModeObserver = NotificationCenter.default.addObserver(
                forName: .NSProcessInfoPowerStateDidChange,
                object: nil,
                queue: .main
            ) { [weak self] _ in
                Task { @MainActor in
                    guard let self else { return }
                    let lp = ProcessInfo.processInfo.isLowPowerModeEnabled
                    if self.lowPowerMode != lp {
                        self.lowPowerMode = lp
                        self.scheduleRefreshTimer()
                        await self.engine.syncCollectorsPowerMode(lowPowerMode: lp)
                        self.collectorProcessRunning = self.engine.isCollectorsRunning
                    }
                }
            }
        }
        if workspaceObservers.isEmpty {
            let wsCenter = NSWorkspace.shared.notificationCenter
            workspaceObservers.append(
                wsCenter.addObserver(forName: NSWorkspace.screensDidSleepNotification, object: nil, queue: .main) { [weak self] _ in
                    Task { @MainActor in
                        self?.handleSleepChange(screenAsleep: true, systemAsleep: nil)
                    }
                }
            )
            workspaceObservers.append(
                wsCenter.addObserver(forName: NSWorkspace.willSleepNotification, object: nil, queue: .main) { [weak self] _ in
                    Task { @MainActor in
                        self?.handleSleepChange(screenAsleep: nil, systemAsleep: true)
                    }
                }
            )
            workspaceObservers.append(
                wsCenter.addObserver(forName: NSWorkspace.screensDidWakeNotification, object: nil, queue: .main) { [weak self] _ in
                    Task { @MainActor in
                        self?.handleSleepChange(screenAsleep: false, systemAsleep: nil)
                    }
                }
            )
            workspaceObservers.append(
                wsCenter.addObserver(forName: NSWorkspace.didWakeNotification, object: nil, queue: .main) { [weak self] _ in
                    Task { @MainActor in
                        self?.handleSleepChange(screenAsleep: nil, systemAsleep: false)
                    }
                }
            )
        }
    }

    private var isAnySleepActive: Bool {
        isScreenAsleep || isSystemAsleep
    }

    private func handleSleepChange(screenAsleep: Bool?, systemAsleep: Bool?) {
        let wasAsleep = isAnySleepActive
        if let s = screenAsleep { isScreenAsleep = s }
        if let s = systemAsleep { isSystemAsleep = s }
        let nowAsleep = isAnySleepActive

        if nowAsleep {
            resetCaptureCheck()
            pendingWakeTask?.cancel()
            pendingWakeTask = nil
            periodicCalendarSyncTask?.cancel()
            periodicCalendarSyncTask = nil
            isPeriodicCalendarSyncInFlight = false
            vaultApprovals.setSleeping(true)
            if !wasAsleep {
                focusSensor?.onSystemSleepChanged(sleeping: true)
                scheduleRefreshTimer()
            }
            return
        }

        if wasAsleep && !nowAsleep {
            if isStandaloneEngineBlocked {
                vaultApprovals.stop()
            } else {
                vaultApprovals.setSleeping(false)
            }
            focusSensor?.onSystemSleepChanged(sleeping: false)
            scheduleRefreshTimer()
            pendingWakeTask?.cancel()
            pendingWakeTask = Task { @MainActor [weak self] in
                try? await Task.sleep(nanoseconds: 1_500_000_000)
                guard !Task.isCancelled, let self, !self.isShuttingDown, !self.isAnySleepActive else { return }
                self.startVaultApprovalsIfAllowed()
                self.periodicRefresh(
                    mode: self.isPopoverVisible ? "full" : "lite",
                    checkSystemState: false
                )
            }
        }
    }

    func setPopoverVisible(_ visible: Bool) {
        let changed = isPopoverVisible != visible
        isPopoverVisible = visible
        if changed {
            scheduleRefreshTimer()
        }
        if visible {
            // Re-validate recent titles strictly from a fresh full response; never display stale pre-close plaintext.
            refreshEpoch += 1
            pulse.recent = []
            periodicRefresh(mode: "full", checkSystemState: true)
        } else {
            // Clear cached recent titles on close so items locked to local_only while closed can never flash on reopen.
            refreshEpoch += 1
            pulse.recent = []
        }
    }

    private func scheduleRefreshTimer() {
        refreshTimer?.invalidate()
        refreshTimer = nil
        // Suspend polling completely while the display or system is asleep (0 wakeups/min).
        if isAnySleepActive {
            return
        }
        // Two-tier adaptive cadence: responsive while popover is visible, quiet in background.
        let cadence: TimeInterval
        if isPopoverVisible {
            cadence = lowPowerMode ? 20.0 : 8.0
        } else {
            cadence = lowPowerMode ? 180.0 : 60.0
        }
        let timer = Timer.scheduledTimer(withTimeInterval: cadence, repeats: true) { [weak self] _ in
            Task { @MainActor in
                guard let self, !self.isAnySleepActive else { return }
                // Avoid repeating synchronous permission probes on every open-popover tick (refreshed on open & permissions window).
                self.periodicRefresh(
                    mode: self.isPopoverVisible ? "full" : "lite",
                    checkSystemState: false
                )
            }
        }
        // Allow macOS timer coalescing to batch wakeups for better energy efficiency.
        timer.tolerance = isPopoverVisible ? 1.0 : 5.0
        refreshTimer = timer
    }

    func shutdown() {
        isShuttingDown = true
        resetCaptureCheck()
        refreshTimer?.invalidate()
        refreshTimer = nil
        bootstrapTask?.cancel()
        bootstrapTask = nil
        restartEngineTask?.cancel()
        restartEngineTask = nil
        pendingWakeTask?.cancel()
        pendingWakeTask = nil
        periodicCalendarSyncTask?.cancel()
        periodicCalendarSyncTask = nil
        isPeriodicCalendarSyncInFlight = false
        activeCalendarSyncTask?.cancel()
        activeCalendarSyncTask = nil
        activeCalendarSyncInteractive = false
        updateNoticeClearTask?.cancel()
        updateNoticeClearTask = nil
        activeRefreshTask?.cancel()
        activeRefreshTask = nil
        if let obs = powerModeObserver {
            NotificationCenter.default.removeObserver(obs)
            powerModeObserver = nil
        }
        if !workspaceObservers.isEmpty {
            let wsCenter = NSWorkspace.shared.notificationCenter
            for obs in workspaceObservers {
                wsCenter.removeObserver(obs)
            }
            workspaceObservers.removeAll()
        }
        vaultApprovals.stop()
        focusSensor?.stop()
        StandaloneSetup.cancelActiveProcesses()
        engine.stopOwnedProcesses()
    }

    func periodicRefresh(mode: String = "full", checkSystemState: Bool = true) {
        guard !showWelcome else { return }
        if isAnySleepActive && !isPopoverVisible {
            return
        }
        if let until = pausedUntil, until <= Date() {
            pausedUntil = nil
            persistPrivacyPause(until: nil)
            focusSensor?.onPrivacyPauseChanged(paused: false)
            statusNote = "隐私暂停已结束，恢复本地采集"
        }
        if checkSystemState {
            if engine.collectionEnabled { refreshPermissions() }
            refreshLoginState()
        }
        refreshCountsAsync(mode: mode)
    }

    func refreshPermissions() {
        guard !isPermissionCheckInFlight else { return }
        isPermissionCheckInFlight = true
        permissionCheckSeq += 1
        let seq = permissionCheckSeq
        Task {
            let status = await Task.detached(priority: .utility) {
                PermissionsManager.checkAll()
            }.value
            if seq > self.appliedPermissionSeq {
                self.appliedPermissionSeq = seq
                self.permissions = status
                self.focusSensor?.recheckAccessibility()
            }
            self.isPermissionCheckInFlight = false
        }
    }

    @discardableResult
    func refreshPermissionsAsync() async -> PermissionStatus {
        permissionCheckSeq += 1
        let seq = permissionCheckSeq
        let status = await Task.detached(priority: .utility) {
            PermissionsManager.checkAll()
        }.value
        if seq > self.appliedPermissionSeq {
            self.appliedPermissionSeq = seq
            self.permissions = status
            self.focusSensor?.recheckAccessibility()
        }
        return self.permissions
    }

    func refreshLoginState() {
        guard !EngineManager.isStandalone else {
            launchAtLogin = false
            return
        }
        let wasEnabled = launchAtLogin
        launchAtLogin = SMAppService.mainApp.status == .enabled
        // Only clean up conflicting LaunchAgents on a fresh transition to .enabled or when a conflicting
        // plist actually exists on disk (avoids spawning launchctl on steady-state menu/settings refreshes).
        if launchAtLogin && isAppOwnedEngine && (!wasEnabled || engine.hasConflictingBackgroundLaunchAgentPlists()) {
            Task { [weak self] in
                guard let self, self.isAppOwnedEngine else { return }
                await self.engine.disableConflictingBackgroundLaunchAgents()
            }
        }
    }

    private func applyPulsePayload(_ p: MenuBarPulse, mode: String, epoch: Int) {
        // Drop responses initiated before a privacy mutation or popover close/reopen boundary.
        guard epoch == refreshEpoch else { return }
        var next = p
        if mode == "lite" || !isPopoverVisible {
            next.recent = []
        }
        self.pulse = next
        vaultApprovals.vaultUnlocked = next.vault.unlocked
        vaultApprovals.blindDelegateArmed = next.vault.blindDelegateArmed
        var c = ChannelCountsSummary()
        c.total = next.totalEvents
        c.plugins = next.pluginTotal
        for ch in next.channels {
            switch ch.source {
            case "browser": c.browser = ch.total
            case "clipboard": c.clipboard = ch.total
            case "ai_chat": c.aiChat = ch.total
            case "voice": c.voice = ch.total
            case "window": c.window = ch.total
            default: break
            }
        }
        self.counts = c
    }

    private func applyPulseRefresh(mode: String = "full") async {
        self.collectorProcessRunning = engine.isCollectorsRunning
        let epoch = refreshEpoch
        let limit = mode == "lite" ? 0 : 2
        if let p = await engine.fetchMenuBarPulse(recentLimit: limit, mode: mode) {
            applyPulsePayload(p, mode: mode, epoch: epoch)
        }
    }

    func refreshCountsAsync(mode: String = "full") {
        // Single-in-flight serialized refresh coordinator: coalesce concurrent ticks, queueing at most one full follow-up.
        if activeRefreshTask != nil {
            if mode == "full" {
                pendingFullRefresh = true
            }
            return
        }
        activeRefreshTask = Task { @MainActor [weak self] in
            guard let self else { return }
            var currentMode = mode
            while !Task.isCancelled {
                self.pendingFullRefresh = false
                await self.performSingleRefreshStep(mode: currentMode)
                if self.pendingFullRefresh && !Task.isCancelled {
                    currentMode = "full"
                    continue
                }
                break
            }
            self.activeRefreshTask = nil
        }
    }

    private func performSingleRefreshStep(mode: String) async {
        let epoch = refreshEpoch
        let limit = mode == "lite" ? 0 : 2
        if let p = await engine.fetchMenuBarPulse(recentLimit: limit, mode: mode) {
            guard !Task.isCancelled, !self.isShuttingDown else { return }
            self.consecutiveHealthFailures = 0
            if !p.engineHostMode.isEmpty {
                self.engineHostMode = p.engineHostMode
            }
            if !self.engineOnline {
                self.engineOnline = true
                self.standalonePortBusy = false
                self.statusNote = self.isAppOwnedEngine
                    ? "Raw Memory 应用托管引擎在线 · 127.0.0.1:\(engine.port)"
                    : "本地引擎在线 · 127.0.0.1:\(engine.port)"
            }
            self.collectorProcessRunning = engine.isCollectorsRunning
            if self.isAppOwnedEngine && engine.collectionEnabled && !engine.isCollectorsRunning {
                await engine.ensureCollectorsRunning()
                guard !Task.isCancelled, !self.isShuttingDown else { return }
                self.collectorProcessRunning = engine.isCollectorsRunning
            }
            self.startVaultApprovalsIfAllowed()
            self.applyPulsePayload(p, mode: mode, epoch: epoch)
            self.maybeRunPeriodicCalendarSync()
            await self.refreshCaptureCheck()
        } else {
            self.resetCaptureCheck()
            let health = await engine.fetchHealth()
            guard !Task.isCancelled, !self.isShuttingDown else { return }
            if EngineManager.isStandalone && health.hostMode == "conflict" {
                self.enterStandaloneConflictState()
                return
            }
            if health.ok {
                self.consecutiveHealthFailures = 0
                self.standalonePortBusy = false
                self.engineHostMode = health.hostMode
                self.engineOnline = true
                self.collectorProcessRunning = engine.isCollectorsRunning
                self.ensureFocusSensorStartedIfAllowed()
                self.startVaultApprovalsIfAllowed()
                return
            }
            self.consecutiveHealthFailures += 1
            self.collectorProcessRunning = engine.isCollectorsRunning
            // Tolerate brief sleep/wake bursts; retry recovery on every 3rd consecutive failure
            if self.consecutiveHealthFailures >= 3 && self.consecutiveHealthFailures % 3 == 0 {
                let recovered = await engine.ensureRunning(preferAppOwned: true)
                guard !Task.isCancelled, !self.isShuttingDown else { return }
                if recovered {
                    self.consecutiveHealthFailures = 0
                    self.standalonePortBusy = false
                    self.engineOnline = true
                    self.engineHostMode = engine.hostMode
                    self.collectorProcessRunning = engine.isCollectorsRunning
                    self.statusNote = "已自动恢复本地引擎 · 127.0.0.1:\(engine.port)"
                    self.ensureFocusSensorStartedIfAllowed()
                    self.startVaultApprovalsIfAllowed()
                    await self.applyPulseRefresh(mode: mode)
                    return
                } else if EngineManager.isStandalone && engine.hostMode == "conflict" {
                    self.enterStandaloneConflictState()
                    return
                }
            }
            if self.consecutiveHealthFailures >= 3 {
                self.engineOnline = false
                self.engineHostMode = "offline"
                self.statusNote = "本地引擎暂时不可达，正在持续自动重试…"
            }
        }
    }

    func toggleRecentEventPrivacy(_ item: PulseRecentItem) {
        let nextTier = item.isLocalOnly ? "shareable" : "local_only"
        // Advance epoch immediately so any pre-mutation in-flight response cannot restore old plaintext.
        refreshEpoch += 1
        if nextTier == "local_only" {
            pulse.recent.removeAll { $0.id == item.id }
        }
        Task {
            let ok = await engine.setEventPrivacy(eventId: item.id, tier: nextTier)
            if ok {
                await self.applyPulseRefresh(mode: "full")
            }
        }
    }

    func startPluginDaemon(_ pluginId: String) {
        guard !busyPluginIds.contains(pluginId) else { return }
        busyPluginIds.insert(pluginId)
        Task {
            defer { self.busyPluginIds.remove(pluginId) }
            let ok = await engine.startPluginDaemon(pluginId: pluginId)
            if ok {
                try? await Task.sleep(nanoseconds: 350_000_000)
                await self.applyPulseRefresh(mode: "full")
            }
        }
    }

    func stopPluginDaemon(_ pluginId: String) {
        guard !busyPluginIds.contains(pluginId) else { return }
        busyPluginIds.insert(pluginId)
        Task {
            defer { self.busyPluginIds.remove(pluginId) }
            let ok = await engine.stopPluginDaemon(pluginId: pluginId)
            if ok {
                try? await Task.sleep(nanoseconds: 350_000_000)
                await self.applyPulseRefresh(mode: "full")
            }
        }
    }

    func restartPluginDaemon(_ pluginId: String) {
        guard !busyPluginIds.contains(pluginId) else { return }
        busyPluginIds.insert(pluginId)
        Task {
            defer { self.busyPluginIds.remove(pluginId) }
            let stopped = await engine.stopPluginDaemon(pluginId: pluginId)
            guard stopped else {
                self.statusNote = "停止插件超时，已中止重启以防重复拉起"
                await self.applyPulseRefresh(mode: "full")
                return
            }
            try? await Task.sleep(nanoseconds: 350_000_000)
            _ = await engine.startPluginDaemon(pluginId: pluginId)
            try? await Task.sleep(nanoseconds: 450_000_000)
            await self.applyPulseRefresh(mode: "full")
        }
    }

    func runAgentHandshakeTest() {
        guard !isTestingMCP else { return }
        isTestingMCP = true
        Task {
            defer { self.isTestingMCP = false }
            let res = await engine.testAgentMCPHandshake()
            self.lastMCPTest = res
            await self.applyPulseRefresh()
        }
    }

    func restartEngineNow() {
        guard !isRestartingEngine, !isShuttingDown else { return }
        isRestartingEngine = true
        statusNote = "正在重启本地引擎与采集器…"
        restartEngineTask = Task { @MainActor [weak self] in
            guard let self else { return }
            defer {
                self.isRestartingEngine = false
                self.restartEngineTask = nil
            }
            let ok = await self.engine.restartOwnedWorkbench()
            guard !Task.isCancelled, !self.isShuttingDown else { return }
            self.engineOnline = ok
            self.engineHostMode = self.engine.hostMode
            self.collectorProcessRunning = self.engine.isCollectorsRunning
            if ok {
                self.standalonePortBusy = false
                self.ensureFocusSensorStartedIfAllowed()
                self.startVaultApprovalsIfAllowed()
                self.statusNote = "本地引擎已重启并恢复在线"
                await self.applyPulseRefresh()
            } else if EngineManager.isStandalone && self.engine.hostMode == "conflict" {
                self.enterStandaloneConflictState()
            } else {
                self.startVaultApprovalsIfAllowed()
                self.statusNote = "重启未成功，请检查 runtime 日志"
            }
        }
    }

    private func showTransientUpdateNotice(_ message: String) {
        updateNoticeClearTask?.cancel()
        updateNoticeClearTask = nil
        updateCheckNotice = message
        guard !isShuttingDown else { return }
        updateNoticeClearTask = Task { @MainActor [weak self] in
            try? await Task.sleep(nanoseconds: 6_000_000_000)
            guard !Task.isCancelled else { return }
            self?.updateCheckNotice = nil
        }
    }

    func checkForUpdatesNow() {
        guard !showWelcome else { return }
        if EngineManager.isStandalone {
            showTransientUpdateNotice("独立版请从原下载渠道检查更新")
            return
        }
        guard !isCheckingUpdate else { return }
        isCheckingUpdate = true
        updateCheckNotice = "正在检查更新…"
        Task { [weak self] in
            guard let self else { return }
            defer { self.isCheckingUpdate = false }
            guard let upd = await self.engine.checkAppUpdate(force: true) else {
                self.showTransientUpdateNotice("检查更新失败，请确认本地引擎在线")
                return
            }
            var nextUpd = upd
            if nextUpd.updateAvailable && !nextUpd.latestVersion.isEmpty {
                // Manual check surfaces an update even if the user dismissed it earlier.
                nextUpd.dismissed = false
                self.pulse.update = nextUpd
                self.showTransientUpdateNotice("发现新版本 \(nextUpd.latestVersion)")
            } else if nextUpd.offline {
                self.pulse.update = nextUpd
                self.showTransientUpdateNotice("当前离线，暂时无法检查更新")
            } else {
                self.pulse.update = nextUpd
                let verSuffix = nextUpd.currentVersion.isEmpty ? "" : " (\(nextUpd.currentVersion))"
                self.showTransientUpdateNotice("当前已是最新版本\(verSuffix)")
            }
        }
    }

    func dismissAvailableUpdate() {
        let ver = pulse.update.latestVersion
        pulse.update.dismissed = true
        Task { [weak self] in
            guard let self else { return }
            if let upd = await self.engine.dismissAppUpdate(version: ver) {
                self.pulse.update = upd
            }
        }
    }

    func openUpdateReleaseNotes() {
        let raw = pulse.update.releaseUrl.trimmingCharacters(in: .whitespacesAndNewlines)
        let allowed = raw.hasPrefix("https://rawmemory.app/") || raw.hasPrefix("https://github.com/rawmemory/")
        if let url = URL(string: allowed ? raw : "https://rawmemory.app/beta") {
            NSWorkspace.shared.open(url)
        }
    }

    nonisolated static let defaultInstallURL = "https://rawmemory.app/install"
    nonisolated static let defaultInstallCommand = "curl -fsSL https://rawmemory.app/install | bash"
    nonisolated static let canonicalInstallCommandPattern =
        #"^curl -fsSL (https://rawmemory\.app/[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*(?:\.sh)?) \| bash\z"#

    private nonisolated static let canonicalInstallCommandRegex: NSRegularExpression? =
        try? NSRegularExpression(pattern: canonicalInstallCommandPattern)

    /// Validate an update `installCommand` strictly against the canonical Wave 3V allowlist
    /// (`^curl -fsSL https://rawmemory\.app/[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*(?:\.sh)? \| bash\z`),
    /// returning the validated HTTPS URL or falling back to `defaultInstallURL`.
    nonisolated static func validatedInstallScriptURL(from rawCommand: String) -> String {
        if rawCommand.unicodeScalars.contains(where: { $0.value < 0x20 || $0.value == 0x7F }) {
            return defaultInstallURL
        }
        let trimmed = rawCommand.trimmingCharacters(in: CharacterSet(charactersIn: " "))
        guard let regex = canonicalInstallCommandRegex else {
            return defaultInstallURL
        }
        let fullRange = NSRange(trimmed.startIndex..., in: trimmed)
        guard let match = regex.firstMatch(in: trimmed, range: fullRange),
              match.numberOfRanges >= 2,
              let urlRange = Range(match.range(at: 1), in: trimmed)
        else {
            return defaultInstallURL
        }
        let url = String(trimmed[urlRange])
        guard url.hasPrefix("https://rawmemory.app/"),
              !url.contains(".."),
              !url.contains("@"),
              !url.contains("\\")
        else {
            return defaultInstallURL
        }
        return url
    }

    /// Build the TLS-hardened installer command (`--proto '=https' --proto-redir '=https' --tlsv1.2`)
    /// from a validated canonical `curl -fsSL https://rawmemory.app/... | bash` command.
    nonisolated static func hardenedInstallCommand(from rawCommand: String) -> String {
        let safeURL = validatedInstallScriptURL(from: rawCommand)
        return "curl --proto '=https' --proto-redir '=https' --tlsv1.2 -fsSL \(safeURL) | bash"
    }

    nonisolated static func sanitizedUpdateVersionLabel(_ rawVer: String) -> String {
        let sanitized = String(
            rawVer.filter { $0.isASCII && ($0.isLetter || $0.isNumber || $0 == "." || $0 == "-" || $0 == "_") }
        )
        return sanitized.isEmpty ? "最新版本" : sanitized
    }

    nonisolated static func renderInstallerUpdateScript(
        installCommand: String,
        latestVersion: String
    ) -> String {
        let safeCmd = hardenedInstallCommand(from: installCommand)
        let targetVer = sanitizedUpdateVersionLabel(latestVersion)
        return """
        #!/bin/bash
        set -euo pipefail
        clear
        echo "============================================"
        echo "  Raw Memory · 自动更新至 \(targetVer)"
        echo "  本地记忆库与加密资料库将完整保留"
        echo "============================================"
        echo ""
        \(safeCmd)
        echo ""
        echo "更新流程已结束，按任意键关闭终端窗口…"
        read -n 1 -s || true
        rm -f "$0"
        rmdir "$(dirname "$0")" 2>/dev/null || true
        """
    }

    /// Atomically create a `0o700` private temporary directory and open a `UUID().command` file
    /// inside it via `O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW` with mode `0o700`.
    nonisolated static func writeInstallerUpdateScript(
        installCommand: String,
        latestVersion: String,
        baseDirectory: URL = FileManager.default.temporaryDirectory
    ) throws -> URL {
        let script = renderInstallerUpdateScript(
            installCommand: installCommand,
            latestVersion: latestVersion
        )
        guard let payload = script.data(using: .utf8) else {
            throw POSIXError(.EINVAL)
        }

        let privateDir = baseDirectory.appendingPathComponent(
            "rawmemory-update-\(UUID().uuidString)",
            isDirectory: true
        )
        guard Darwin.mkdir(privateDir.path, mode_t(0o700)) == 0 else {
            throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
        }
        var dirStat = stat()
        guard Darwin.lstat(privateDir.path, &dirStat) == 0,
              (dirStat.st_mode & S_IFMT) == S_IFDIR,
              dirStat.st_uid == Darwin.getuid()
        else {
            _ = Darwin.rmdir(privateDir.path)
            throw POSIXError(.EACCES)
        }
        _ = Darwin.chmod(privateDir.path, mode_t(0o700))

        let scriptURL = privateDir.appendingPathComponent(
            "rawmemory-update-\(UUID().uuidString).command"
        )
        let fd = Darwin.open(
            scriptURL.path,
            O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW,
            mode_t(0o700)
        )
        guard fd >= 0 else {
            let err = errno
            _ = Darwin.rmdir(privateDir.path)
            throw POSIXError(POSIXErrorCode(rawValue: err) ?? .EIO)
        }

        var fileStat = stat()
        guard Darwin.fstat(fd, &fileStat) == 0,
              (fileStat.st_mode & S_IFMT) == S_IFREG,
              fileStat.st_uid == Darwin.getuid()
        else {
            Darwin.close(fd)
            _ = Darwin.unlink(scriptURL.path)
            _ = Darwin.rmdir(privateDir.path)
            throw POSIXError(.EACCES)
        }
        _ = Darwin.fchmod(fd, mode_t(0o700))

        let writeOK: Bool = payload.withUnsafeBytes { rawBuf in
            guard let base = rawBuf.baseAddress else { return payload.isEmpty }
            var offset = 0
            let total = rawBuf.count
            while offset < total {
                let n = Darwin.write(fd, base.advanced(by: offset), total - offset)
                if n > 0 {
                    offset += n
                } else if n < 0 && errno == EINTR {
                    continue
                } else {
                    return false
                }
            }
            return true
        }
        let closeOK = Darwin.close(fd) == 0
        guard writeOK && closeOK else {
            _ = Darwin.unlink(scriptURL.path)
            _ = Darwin.rmdir(privateDir.path)
            throw POSIXError(.EIO)
        }
        return scriptURL
    }

    /// Launch a detached `.command` script in macOS Terminal so the installer can safely
    /// quit, replace, and relaunch `/Applications/Raw Memory.app` without killing itself mid-run.
    @discardableResult
    func launchInstallerUpdateInTerminal() -> Bool {
        // The legacy installer replaces a different app and registers background services.
        guard !EngineManager.isStandalone else { return false }
        do {
            let scriptURL = try Self.writeInstallerUpdateScript(
                installCommand: pulse.update.installCommand,
                latestVersion: pulse.update.latestVersion
            )
            let opened = NSWorkspace.shared.open(scriptURL)
            if opened {
                showTransientUpdateNotice("已在终端启动更新程序…")
            } else {
                _ = Darwin.unlink(scriptURL.path)
                _ = Darwin.rmdir(scriptURL.deletingLastPathComponent().path)
            }
            return opened
        } catch {
            showTransientUpdateNotice("无法拉起终端，请前往发布页更新")
            return false
        }
    }

    private func maybeRunPeriodicCalendarSync() {
        guard engine.collectionEnabled else { return }
        guard engineOnline,
              !isAnySleepActive,
              !isPrivacyPaused,
              !isSyncing,
              !isPeriodicCalendarSyncInFlight,
              (permissions.calendar || permissions.reminders)
        else { return }
        let now = Date()
        if let last = lastPeriodicCalendarSyncAt,
           now.timeIntervalSince(last) < Self.periodicCalendarSyncInterval
        {
            return
        }
        isPeriodicCalendarSyncInFlight = true
        lastPeriodicCalendarSyncAt = now
        let includeReminders = permissions.reminders
        periodicCalendarSyncTask = Task { @MainActor [weak self] in
            guard let self else { return }
            defer {
                self.isPeriodicCalendarSyncInFlight = false
                self.periodicCalendarSyncTask = nil
            }
            guard await self.engine.isConnectorEnabled("calendar.local") else { return }
            guard !Task.isCancelled, !self.isAnySleepActive, !self.isPrivacyPaused else { return }
            _ = await self.syncNativeCalendar(
                daysBack: 30,
                daysAhead: 14,
                includeReminders: includeReminders,
                promptIfNeeded: false,
                defaultPrivacyTier: "local_only"
            )
        }
    }

    func syncNativeCalendar(
        daysBack: Int = 30,
        daysAhead: Int = 14,
        includeReminders: Bool = true,
        promptIfNeeded: Bool = true,
        defaultPrivacyTier: String = "local_only",
        includeSubscriptions: Bool = false
    ) async -> CalendarSyncResult {
        // Serialize EventKit access so overlapping periodic/manual syncs never race on EKEventStore.reset().
        while let pending = activeCalendarSyncTask {
            if !promptIfNeeded || activeCalendarSyncInteractive {
                return await pending.value
            }
            _ = await pending.value
        }

        guard let sensor = calendarSensor else {
            return CalendarSyncResult(
                ok: false,
                status: "unavailable",
                calendarCount: 0,
                reminderCount: 0,
                calendarTruncated: 0,
                reminderTruncated: 0,
                created: 0,
                existing: 0,
                calendarAuthorized: permissions.calendar,
                remindersAuthorized: permissions.reminders,
                privacyTier: defaultPrivacyTier,
                note: "系统日历同步组件尚未初始化",
                calendarsScanned: [],
                reminderListsScanned: [],
                skippedSubscriptionCalendars: 0,
                syncedAtMs: Int64(Date().timeIntervalSince1970 * 1000.0)
            )
        }
        activeCalendarSyncSeq += 1
        let mySeq = activeCalendarSyncSeq
        let task = Task<CalendarSyncResult, Never> { @MainActor [weak self] in
            defer {
                if self?.activeCalendarSyncSeq == mySeq {
                    self?.activeCalendarSyncTask = nil
                    self?.activeCalendarSyncInteractive = false
                }
            }
            return await sensor.syncNow(
                daysBack: daysBack,
                daysAhead: daysAhead,
                includeReminders: includeReminders,
                promptIfNeeded: promptIfNeeded,
                defaultPrivacyTier: defaultPrivacyTier,
                includeSubscriptions: includeSubscriptions
            )
        }
        activeCalendarSyncTask = task
        activeCalendarSyncInteractive = promptIfNeeded

        let res = await task.value
        _ = await refreshPermissionsAsync()
        if res.created > 0 {
            sessionCapturedCount += res.created
        }
        if res.ok {
            if let c = await engine.fetchChannelCounts() {
                self.counts = c
            }
        }
        if promptIfNeeded || res.created > 0 || res.status == "privacy_paused" {
            self.statusNote = res.note
        }
        return res
    }

    func requestOrOpenCalendarPermission() {
        Task {
            _ = await requestPermission("calendars")
        }
    }

    func requestOrOpenRemindersPermission() {
        Task {
            _ = await requestPermission("reminders")
        }
    }

    @discardableResult
    func requestPermission(_ rawKey: String) async -> PermissionStatus {
        let key = rawKey.trimmingCharacters(in: .whitespacesAndNewlines)
        let current = await refreshPermissionsAsync()
        switch key {
        case "calendars", "calendar":
            if current.calendarState == "not_determined" {
                _ = await calendarSensor.requestCalendarAccess(promptIfNeeded: true)
                let after = await refreshPermissionsAsync()
                self.statusNote = after.calendar
                    ? "已开启日历只读权限"
                    : "尚未开启日历权限，可在系统设置中随时开启"
                return after
            } else {
                PermissionsManager.openCalendarsSettings()
                return current
            }
        case "reminders":
            if current.remindersState == "not_determined" {
                _ = await calendarSensor.requestRemindersAccess(promptIfNeeded: true)
                let after = await refreshPermissionsAsync()
                self.statusNote = after.reminders
                    ? "已开启提醒事项只读权限"
                    : "尚未开启提醒事项权限，可在系统设置中随时开启"
                return after
            } else {
                PermissionsManager.openRemindersSettings()
                return current
            }
        case "accessibility":
            if current.accessibility {
                PermissionsManager.openAccessibilitySettings()
            } else {
                PermissionsManager.requestAccessibility()
            }
            return await refreshPermissionsAsync()
        case "fullDiskAccess":
            PermissionsManager.openFullDiskAccessSettings()
            return await refreshPermissionsAsync()
        case "screenRecording":
            if current.screenRecording {
                PermissionsManager.openScreenRecordingSettings()
            } else {
                PermissionsManager.requestScreenRecording()
            }
            return await refreshPermissionsAsync()
        default:
            return current
        }
    }

    @discardableResult
    func relaunchSelfForPermissions() -> Bool {
        guard !isShuttingDown, PermissionsManager.canScheduleBundleRelaunch() else {
            statusNote = "请手动退出并重新打开 Raw Memory 使权限生效"
            return false
        }
        statusNote = "正在重启 Raw Memory 以使新权限生效…"
        shutdown()
        guard PermissionsManager.scheduleBundleRelaunch() else {
            statusNote = "未能自动重启，请手动重新打开 Raw Memory"
            return false
        }
        NSApp.terminate(nil)
        return true
    }

    func setPrivacyPause(minutes: Int?) {
        resetCaptureCheck()
        if let m = minutes, m > 0 {
            let until = Date().addingTimeInterval(TimeInterval(m * 60))
            pausedUntil = until
            persistPrivacyPause(until: until)
            focusSensor?.onPrivacyPauseChanged(paused: true)
            statusNote = "已全局暂停采集 \(m) 分钟（含后台 watcher 与原生传感器）"
        } else {
            pausedUntil = nil
            persistPrivacyPause(until: nil)
            focusSensor?.onPrivacyPauseChanged(paused: false)
            statusNote = "已恢复本地采集"
        }
    }

    private func loadPersistedPrivacyPause() {
        guard FileManager.default.fileExists(atPath: pauseFileURL.path),
              let data = try? Data(contentsOf: pauseFileURL),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let untilMs = obj["paused_until_ms"] as? Int64
        else { return }
        let dt = Date(timeIntervalSince1970: Double(untilMs) / 1000.0)
        if dt > Date() {
            pausedUntil = dt
        } else {
            try? FileManager.default.removeItem(at: pauseFileURL)
        }
    }

    private func persistPrivacyPause(until: Date?) {
        if let dt = until {
            let payload: [String: Any] = [
                "paused_until_ms": Int64(dt.timeIntervalSince1970 * 1000.0),
                "updated_at_ms": Int64(Date().timeIntervalSince1970 * 1000.0),
            ]
            if let data = try? JSONSerialization.data(withJSONObject: payload) {
                try? FileManager.default.createDirectory(
                    at: pauseFileURL.deletingLastPathComponent(),
                    withIntermediateDirectories: true
                )
                try? data.write(to: pauseFileURL, options: .atomic)
            }
        } else {
            try? FileManager.default.removeItem(at: pauseFileURL)
        }
    }

    func launchAtLoginStatusString() -> String {
        guard !EngineManager.isStandalone else { return "unsupported" }
        switch SMAppService.mainApp.status {
        case .enabled: return "enabled"
        case .requiresApproval: return "requiresApproval"
        case .notRegistered: return "notRegistered"
        case .notFound: return "notFound"
        @unknown default: return "unknown"
        }
    }

    func toggleLaunchAtLogin(_ enabled: Bool) {
        guard !EngineManager.isStandalone else {
            launchAtLogin = false
            statusNote = "独立试用版不支持管理开机自启，以免影响既有后台服务"
            return
        }
        do {
            if enabled {
                try SMAppService.mainApp.register()
            } else {
                try SMAppService.mainApp.unregister()
            }
            let status = SMAppService.mainApp.status
            launchAtLogin = status == .enabled
            if enabled {
                if status == .enabled {
                    statusNote = "已开启登录时自动启动"
                    Task { [weak self] in
                        guard let self else { return }
                        let wasAppOwned = self.engine.isAppOwned
                        await self.engine.disableConflictingBackgroundLaunchAgents()
                        if !wasAppOwned {
                            let ok = await self.engine.ensureRunning(preferAppOwned: true)
                            self.engineOnline = ok
                            self.engineHostMode = self.engine.hostMode
                        }
                    }
                } else if status == .requiresApproval {
                    // Do not delete fallback LaunchAgents before System Settings approval completes.
                    statusNote = "请在「系统设置 → 通用 → 登录项」中允许 Raw Memory"
                } else {
                    statusNote = "开机自启需将 Raw Memory.app 放入 /Applications"
                }
            } else {
                statusNote = launchAtLogin ? "已开启登录时自动启动" : "已关闭登录时自动启动"
            }
        } catch {
            launchAtLogin = SMAppService.mainApp.status == .enabled
            statusNote = enabled
                ? "开机自启需将 Raw Memory.app 放入 /Applications"
                : "关闭开机自启失败，请稍后重试"
        }
    }

    func syncAllChannelsNow() {
        guard !isSyncing else { return }
        if isPrivacyPaused {
            statusNote = "当前处于隐私暂停中，请先恢复后再同步"
            return
        }
        isSyncing = true
        statusNote = "正在同步浏览器、剪贴板、AI 对话、语音记录与已启用原生来源…"
        Task {
            defer { self.isSyncing = false }
            let brOK = await engine.triggerCollectorSync("browser")
            let clOK = await engine.triggerCollectorSync("clipcontext")
            let aiOK = await engine.triggerCollectorSync("ai_chat")
            let auOK = await engine.triggerCollectorSync("audio")
            var failed: [String] = []
            if !brOK { failed.append("浏览器") }
            if !clOK { failed.append("剪贴板") }
            if !aiOK { failed.append("AI 对话") }
            if !auOK { failed.append("语音记录") }
            if (self.permissions.calendar || self.permissions.reminders),
               await engine.isConnectorEnabled("calendar.local")
            {
                self.lastPeriodicCalendarSyncAt = Date()
                let calRes = await self.syncNativeCalendar(
                    daysBack: 30,
                    daysAhead: 14,
                    includeReminders: self.permissions.reminders,
                    promptIfNeeded: false,
                    defaultPrivacyTier: "local_only"
                )
                if !calRes.ok { failed.append("日历") }
            }
            await self.applyPulseRefresh()
            if failed.isEmpty {
                self.statusNote = "同步完成 · 今日 +\(self.pulse.todayTotal.formatted()) 条"
            } else {
                self.statusNote = "部分来源同步失败（\(failed.joined(separator: "、"))）"
            }
        }
    }

    func openInDefaultBrowser() {
        NSWorkspace.shared.open(engine.baseURL)
    }

    func permissionsPayload(_ status: PermissionStatus) -> [String: Any] {
        [
            "accessibility": status.accessibility,
            "fullDiskAccess": status.fullDiskAccess,
            "screenRecording": status.screenRecording,
            "calendar": status.calendar,
            "reminders": status.reminders,
            "calendarState": status.calendarState,
            "remindersState": status.remindersState,
            "signingStable": PermissionsManager.hasStableSigningIdentity(),
        ]
    }

    func nativeStatusPayload() -> [String: Any] {
        return [
            "ok": true,
            "nativeHost": true,
            "engineOnline": engineOnline,
            "engineHostMode": engineHostMode,
            "isAppOwned": isAppOwnedEngine,
            "privacyPaused": isPrivacyPaused,
            "launchAtLogin": launchAtLogin,
            "launchAtLoginStatus": launchAtLoginStatusString(),
            "canManageLaunchAtLogin": !EngineManager.isStandalone,
            "vaultApprovalWatcher": [
                "active": isVaultApprovalWatcherActive,
                "watching": vaultApprovals.isWatching,
                "status": vaultApprovals.watcherStatus,
            ],
            "permissions": permissionsPayload(permissions),
        ]
    }

    func nativeStatusPayloadFresh() async -> [String: Any] {
        refreshLoginState()
        _ = await refreshPermissionsAsync()
        return nativeStatusPayload()
    }
}
