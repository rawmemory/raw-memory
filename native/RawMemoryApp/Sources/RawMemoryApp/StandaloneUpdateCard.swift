import AppKit
import SwiftUI

/// One coordinator serves both the menu and the workbench. Only SwiftUI
/// buttons may start a download or exchange bundles. The web bridge can check.
@MainActor
final class StandaloneUpdates: ObservableObject {
    enum Phase: Equatable {
        case hidden, checking, available, downloading, verifying, ready, activating, noUpdate
        case failed(String), recovery
    }

    @Published private(set) var phase: Phase = .hidden
    @Published private(set) var progress: Double = 0
    private(set) var release: StandaloneRelease?
    private var lastCheck: Date?
    private var task: Task<Void, Never>?
    private var staged: URL?
    private var installer: StandaloneUpdateInstaller?
    private var relaunch: Process?
    private var manual = false
    private let current = Bundle.main.object(forInfoDictionaryKey: "RawMemoryRelease") as? String
    private let ignored = "rawmemory.dismissedStandaloneRelease"

    private lazy var team = try? StandaloneUpdateInstaller.runningTeam()

    var supported: Bool {
        EngineManager.isStandalone && Bundle.main.bundleIdentifier == StandaloneRelease.identifier
            && current.flatMap(StandaloneRelease.version) != nil && !StandaloneSetup.mustMove
            && ProcessInfo.processInfo.environment["RAWMEMORY_UPDATE_CHECK_DISABLED"] != "1" && team != nil
    }

    static func canPoll(after lastCheck: Date?, now: Date) -> Bool {
        guard let lastCheck else { return true }
        return !(0..<21600).contains(now.timeIntervalSince(lastCheck))
    }

    static func presentation(tag: String?, ignored: String?, manual: Bool) -> Phase {
        guard let tag else { return manual ? .noUpdate : .hidden }
        return manual || ignored != tag ? .available : .hidden
    }

    func check(manually: Bool) {
        guard supported, let current, phase != .recovery else { return }
        if task != nil {
            if manually && (phase == .hidden || phase == .checking) {
                manual = true
                phase = .checking
            }
            return
        }
        if staged != nil {
            if manually { phase = .ready }
            return
        }
        if !manually {
            guard phase == .hidden && Self.canPoll(after: lastCheck, now: Date()) else { return }
        }
        lastCheck = Date()
        manual = manually
        phase = manually ? .checking : .hidden
        task = Task {
            defer { task = nil }
            do {
                let latest = try await UpdateTransfer.check(current: current)
                guard !Task.isCancelled else { return }
                release = latest
                phase = Self.presentation(tag: latest?.tag, ignored: UserDefaults.standard.string(forKey: ignored),
                                          manual: manual)
            } catch {
                phase = manual && !Task.isCancelled ? .failed("暂时无法核对独立版，请稍后重试。") : .hidden
            }
        }
    }

    func hide(ignore: Bool = false) {
        guard task == nil, phase != .recovery else { return }
        if ignore, phase == .available, let release {
            UserDefaults.standard.set(release.tag, forKey: ignored)
        }
        phase = .hidden
    }

    func cancel() {
        if phase == .downloading || phase == .verifying { task?.cancel() }
    }

    func shutdown() {
        task?.cancel()
        if phase != .activating && phase != .recovery { discardStaging() }
    }

    private func discardStaging() {
        if let staged { try? FileManager.default.removeItem(at: staged.deletingLastPathComponent()) }
        staged = nil
        installer = nil
    }

    func download() {
        guard task == nil, supported, phase == .available, let release, let current,
              let raw = Bundle.main.object(forInfoDictionaryKey: "CFBundleVersion") as? String,
              let build = Int(raw), let team else { return }
        progress = 0
        phase = .downloading
        task = Task { [self] in
            defer { task = nil }
            let image = FileManager.default.temporaryDirectory.resolvingSymlinksInPath()
                .appendingPathComponent(UUID().uuidString + ".dmg")
            defer { try? FileManager.default.removeItem(at: image) }
            do {
                let candidate = StandaloneUpdateInstaller(
                    release: release, installed: Bundle.main.bundleURL.resolvingSymlinksInPath(),
                    currentTag: current, currentBuild: build, team: team)
                try await Self.preflight(candidate)
                let transfer = UpdateTransfer(limit: StandaloneRelease.limit, isFeed: false) { [weak self] value in
                    Task { @MainActor in
                        if let self, self.phase == .downloading { self.progress = max(self.progress, value) }
                    }
                }
                try await transfer.fetch(release.download, to: image)
                try Task.checkCancellation()
                phase = .verifying
                staged = try await Self.stage(candidate, image: image)
                try Task.checkCancellation()
                installer = candidate
                phase = .ready
            } catch {
                discardStaging()
                if Task.isCancelled { phase = .available }
                else if error is UpdateFailure {
                    phase = .failed("未能确认签名、版本或写入权限，已保留当前应用。")
                } else { phase = .failed("下载或暂存失败，请检查网络和可用空间。") }
            }
        }
    }

    // Keep synchronous disk and signature checks off the main actor.
    private nonisolated static func preflight(_ candidate: StandaloneUpdateInstaller) async throws {
        try candidate.validateCurrent()
        try Task.checkCancellation()
    }

    private nonisolated static func stage(_ candidate: StandaloneUpdateInstaller, image: URL) async throws -> URL {
        try candidate.prepare(image: image)
    }

    private nonisolated static func revalidate(_ candidate: StandaloneUpdateInstaller, staged: URL) async throws {
        try candidate.validateActivation(staged)
    }

    func restart() {
        guard task == nil, phase == .ready, supported, let installer, let staged else { return }
        phase = .activating
        task = Task {
            defer { task = nil }
            do {
                try await Self.revalidate(installer, staged: staged)
                try Task.checkCancellation()
                guard NSRunningApplication.runningApplications(withBundleIdentifier: StandaloneRelease.identifier)
                    .allSatisfy({ $0.processIdentifier == ProcessInfo.processInfo.processIdentifier })
                else { throw UpdateFailure.activation }
                try StandaloneUpdateInstaller.exchange(installer.installed, staged) {
                    relaunch = PermissionsManager.scheduleBundleRelaunch()
                    return relaunch?.isRunning == true
                }
                // Never remove the previous copy in the replacement directory.
                self.staged = nil
                NSApp.terminate(nil)
            } catch UpdateFailure.recovery {
                phase = .recovery
            } catch {
                discardStaging()
                phase = .failed("更新未完成，原应用已保留。请重新检查。")
            }
        }
    }
}

struct StandaloneUpdateCard: View {
    @ObservedObject var updates: StandaloneUpdates

    var body: some View {
        if updates.phase != .hidden {
            VStack(alignment: .leading, spacing: 8) {
                switch updates.phase {
                case .available:
                    Text("可用更新 " + (updates.release?.tag ?? "")).font(.headline)
                    Text("应用与内置命令行工具一起更新。下载完成后再重启。")
                    HStack {
                        Button("下载更新") { updates.download() }.buttonStyle(.borderedProminent)
                        Button("稍后") { updates.hide() }
                        Menu("更多") {
                            if let release = updates.release,
                               let page = URL(string: StandaloneRelease.page + "tag/" + release.tag) {
                                Link("发行说明", destination: page)
                            }
                            Button("忽略此版本") { updates.hide(ignore: true) }
                        }.fixedSize()
                    }
                case .checking: ProgressView("正在核对独立版…")
                case .downloading, .verifying:
                    if updates.phase == .downloading && updates.progress > 0 {
                        ProgressView("正在下载更新", value: updates.progress)
                    } else {
                        ProgressView(updates.phase == .verifying ? "正在核对签名和版本…" : "正在准备下载…")
                    }
                    Button("取消") { updates.cancel() }
                case .ready:
                    Text("更新已就绪").font(.headline)
                    Text("先保存工作。重启后请重新打开已连接的助手会话。")
                    HStack {
                        Button("重启并更新") { updates.restart() }.buttonStyle(.borderedProminent)
                        Button("稍后") { updates.hide() }
                    }
                case .activating: ProgressView("正在更新并重启…")
                case .failed(let message):
                    Text(message)
                    HStack {
                        Button("重试") { updates.check(manually: true) }
                        Button("关闭") { updates.hide() }
                    }
                case .noUpdate:
                    Text("暂未发现可用更新。")
                    Button("关闭") { updates.hide() }
                case .recovery:
                    Text("更新回退失败。请从官网下载已签名的独立版恢复应用。")
                    Link("打开下载页", destination: URL(string: "https://rawmemory.app/zh/beta#standalone")!)
                case .hidden: EmptyView()
                }
            }
            .font(.system(size: 13)).fixedSize(horizontal: false, vertical: true)
            .padding(14).frame(maxWidth: 300, alignment: .leading)
            .background(.regularMaterial, in: RoundedRectangle(cornerRadius: 14))
            .shadow(color: .black.opacity(0.12), radius: 8, y: 3)
        }
    }
}
