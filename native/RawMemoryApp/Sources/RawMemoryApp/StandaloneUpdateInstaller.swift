import Darwin
import Foundation
import Security

/// A staged copy lives on the destination volume. The old application remains
/// intact through download, verification and any failed exchange.
struct StandaloneUpdateInstaller {
    let release: StandaloneRelease
    let installed: URL
    let currentTag: String
    let currentBuild: Int
    let team: String

    static func runningTeam() throws -> String {
        var code: SecCode?
        var executable: SecStaticCode?
        var attributes: CFDictionary?
        guard SecCodeCopySelf([], &code) == errSecSuccess, let code,
              SecCodeCopyStaticCode(code, [], &executable) == errSecSuccess, let executable,
              SecCodeCopySigningInformation(executable, SecCSFlags(rawValue: kSecCSSigningInformation),
                                            &attributes) == errSecSuccess,
              let team = (attributes as? [String: Any])?[kSecCodeInfoTeamIdentifier as String] as? String,
              team.wholeMatch(of: #/[A-Z0-9]{10}/#) != nil
        else { throw UpdateFailure.untrusted }
        return team
    }

    private func tool(_ executable: String, _ arguments: [String]) throws {
        let child = Process()
        child.executableURL = URL(fileURLWithPath: executable)
        child.arguments = arguments
        child.environment = ["PATH": "/usr/bin:/bin:/usr/sbin:/sbin"]
        child.standardInput = FileHandle.nullDevice
        child.standardOutput = FileHandle.nullDevice
        child.standardError = FileHandle.nullDevice
        try child.run()
        let timeout = DispatchWorkItem { if child.isRunning { child.terminate() } }
        DispatchQueue.global().asyncAfter(deadline: .now() + 100, execute: timeout)
        defer { timeout.cancel() }
        child.waitUntilExit()
        guard child.terminationReason == .exit && child.terminationStatus == 0
        else { throw UpdateFailure.untrusted }
    }

    /// Pin to the running company's Developer ID, independent of the feed,
    /// with the standard Apple Developer ID intermediate and leaf extensions.
    private func verify(_ path: URL, image: Bool) throws {
        let requirement = "anchor apple generic and notarized and certificate 1[field.1.2.840.113635.100.6.2.6] exists"
            + " and certificate leaf[field.1.2.840.113635.100.6.1.13] exists"
            + " and certificate leaf[subject.OU] = \"\(team)\""
            + (image ? "" : " and identifier \"\(StandaloneRelease.identifier)\"")
        guard path.resolvingSymlinksInPath().path == path.standardizedFileURL.path
        else { throw UpdateFailure.untrusted }
        try tool("/usr/bin/codesign", ["--verify", "--strict", "-R=" + requirement, path.path])
        if !image {
            try tool("/usr/bin/codesign", ["--verify", "--strict", "--deep", path.path])
        }
        let assessment = image ? ["open", "--context", "context:primary-signature"] : ["execute"]
        try tool("/usr/sbin/spctl", ["--assess", "--type"] + assessment + [path.path])
    }

    static func validateBundle(_ app: URL, tag: String, newerThan build: Int) throws -> Int {
        let plist = try Data(contentsOf: app.appendingPathComponent("Contents/Info.plist"))
        guard let info = try PropertyListSerialization.propertyList(from: plist, format: nil) as? [String: Any],
              info["CFBundleIdentifier"] as? String == StandaloneRelease.identifier,
              info["RawMemoryEmbeddedEngine"] as? Bool == true,
              info["RawMemoryRelease"] as? String == tag,
              info["CFBundleExecutable"] as? String == "RawMemoryApp",
              let number = info["CFBundleVersion"] as? String, let next = Int(number), next > build,
              let minimum = info["LSMinimumSystemVersion"] as? String,
              let system = StandaloneRelease.version("v" + minimum + (minimum.split(separator: ".").count == 2 ? ".0" : "")),
              ProcessInfo.processInfo.isOperatingSystemAtLeast(OperatingSystemVersion(
                majorVersion: system[0], minorVersion: system[1], patchVersion: system[2]))
        else { throw UpdateFailure.incompatible }
        let runtime = app.appendingPathComponent("Contents/Resources/runtime")
        let version = tag.dropFirst().replacingOccurrences(of: "-beta.", with: "b")
        let metadata = runtime.appendingPathComponent(
            "lib/python3.12/site-packages/context_instrumentality-\(version).dist-info/METADATA")
        let headers = try String(contentsOf: metadata, encoding: .utf8)
            .components(separatedBy: "\n\n")[0].components(separatedBy: "\n")
        guard headers.contains("Name: context-instrumentality"), headers.contains("Version: " + version),
              FileManager.default.fileExists(atPath: runtime.appendingPathComponent(".raw-memory-bundled").path),
              FileManager.default.isExecutableFile(atPath: runtime.appendingPathComponent("bin/raw-memory").path)
        else { throw UpdateFailure.incompatible }
        return next
    }

    func validateCurrent() throws {
        let files = FileManager.default
        guard installed.pathExtension == "app", files.isWritableFile(atPath: installed.deletingLastPathComponent().path),
              let current = StandaloneRelease.version(currentTag), let target = StandaloneRelease.version(release.tag),
              current.lexicographicallyPrecedes(target),
              try Self.validateBundle(installed, tag: currentTag, newerThan: 0) == currentBuild
        else { throw UpdateFailure.incompatible }
        try verify(installed, image: false)
    }

    func prepare(image: URL) throws -> URL {
        let files = FileManager.default
        try release.verifyBytes(image)
        try verify(image, image: true)
        try Task.checkCancellation()
        let mount = image.deletingLastPathComponent().appendingPathComponent(UUID().uuidString)
        try files.createDirectory(at: mount, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
        defer { _ = rmdir(mount.path) }
        try tool("/usr/bin/hdiutil", ["attach", "-readonly", "-noautoopen", "-nobrowse", "-mountpoint",
                                      mount.path, image.path])
        defer { try? tool("/usr/bin/hdiutil", ["detach", mount.path]) }
        let source = mount.appendingPathComponent(StandaloneRelease.app)
        let entries = try files.contentsOfDirectory(atPath: mount.path).filter { !$0.hasPrefix(".") }
        let applications = mount.appendingPathComponent("Applications")
        guard Set(entries) == Set([StandaloneRelease.app, "Applications"]),
              try files.destinationOfSymbolicLink(atPath: applications.path) == "/Applications"
        else { throw UpdateFailure.untrusted }
        try verify(source, image: false)
        try Task.checkCancellation()
        let directory = try files.url(for: .itemReplacementDirectory, in: .userDomainMask,
                                      appropriateFor: installed, create: true).resolvingSymlinksInPath()
        let staged = directory.appendingPathComponent(StandaloneRelease.app)
        do {
            try files.copyItem(at: source, to: staged)
            try verify(staged, image: false)
            _ = try Self.validateBundle(staged, tag: release.tag, newerThan: currentBuild)
            try Task.checkCancellation()
            return staged
        } catch {
            try? files.removeItem(at: directory)
            throw error
        }
    }

    /// Recheck both sides after the user decides to restart. A failed swap
    /// leaves both directories untouched. A failed launch reservation swaps back.
    func validateActivation(_ staged: URL) throws {
        try validateCurrent()
        try verify(staged, image: false)
        _ = try Self.validateBundle(staged, tag: release.tag, newerThan: currentBuild)
        try Task.checkCancellation()
    }

    static func exchange(_ live: URL, _ staged: URL, schedule: () -> Bool) throws {
        let descriptor = open(live.path, O_DIRECTORY | O_RDONLY | O_NOFOLLOW)
        guard descriptor >= 0 else { throw UpdateFailure.activation }
        defer { close(descriptor) }
        guard flock(descriptor, LOCK_EX | LOCK_NB) == 0 else { throw UpdateFailure.activation }
        func swap() -> Bool {
            renamex_np(live.path, staged.path, UInt32(RENAME_SWAP)) == 0
        }
        guard swap() else { throw UpdateFailure.activation }
        if !schedule() {
            guard swap() else { throw UpdateFailure.recovery }
            throw UpdateFailure.activation
        }
    }
}
