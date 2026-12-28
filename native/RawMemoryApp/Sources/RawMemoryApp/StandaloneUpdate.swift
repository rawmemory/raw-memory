// The CLI update cache and its URLs are intentionally never consulted here.
import CryptoKit
import Foundation

enum UpdateFailure: Error {
    case invalidRelease, untrusted, incompatible, activation, recovery
}

struct StandaloneRelease: Equatable {
    let tag: String
    let digest: String
    let download: URL

    static let identifier = "app.rawmemory.desktop.standalone"
    static let app = "Raw Memory Standalone.app"
    static let feed = URL(string: "https://rawmemory.app/install-assets/RELEASE_MANIFEST.json")!
    static let page = "https://github.com/rawmemory/raw-memory/releases/"
    static let limit: Int64 = 256 * 1024 * 1024

    static func version(_ tag: String) -> [Int]? {
        guard tag.utf8.count <= 64, let match = tag.wholeMatch(
            of: #/v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:-beta\.([1-9][0-9]*))?/#),
              let major = Int(match.1), let minor = Int(match.2), let patch = Int(match.3),
              let beta = Int(match.4 ?? "0")
        else { return nil }
        return [major, minor, patch, beta == 0 ? 1 : 0, beta]
    }

    private struct Manifest: Decodable {
        let release_tag: String
    }

    /// Only read the version from the common release manifest. Never install
    /// the external-engine DMG, follow a manifest URL or run a manifest command.
    static func nextTag(_ feedData: Data, current: String) throws -> String? {
        let tag = try JSONDecoder().decode(Manifest.self, from: feedData).release_tag
        guard let installed = version(current), let target = version(tag)
        else { throw UpdateFailure.invalidRelease }
        guard installed.lexicographicallyPrecedes(target), installed[3] == 0 || target[3] == 1
        else { return nil }
        return tag
    }

    static func asset(_ tag: String) throws -> URL {
        guard version(tag) != nil,
              let url = URL(string: page + "download/\(tag)/RawMemory-Standalone-\(tag)-darwin-arm64.dmg")
        else { throw UpdateFailure.invalidRelease }
        return url
    }

    init(tag: String, checksum: Data) throws {
        let download = try Self.asset(tag)
        let line = String(decoding: checksum, as: UTF8.self).trimmingCharacters(in: .newlines)
        let hash = String(line.prefix(64))
        guard hash.wholeMatch(of: #/[a-f0-9]{64}/#) != nil, line == hash + "  " + download.lastPathComponent
        else { throw UpdateFailure.invalidRelease }
        self.tag = tag
        self.download = download
        self.digest = hash
    }

    func verifyBytes(_ url: URL) throws {
        let file = try FileHandle(forReadingFrom: url)
        defer { try? file.close() }
        var size: Int64 = 0
        var hash = SHA256()
        while let chunk = try file.read(upToCount: 1024 * 1024), !chunk.isEmpty {
            size += Int64(chunk.count)
            guard size <= Self.limit else { throw UpdateFailure.untrusted }
            hash.update(data: chunk)
        }
        guard size > 0, hash.finalize().map({ String(format: "%02x", $0) }).joined() == digest
        else { throw UpdateFailure.untrusted }
    }
}

/// The request and all redirect handling are native. Only the public release
/// list and an explicitly requested asset ever leave the device.
final class UpdateTransfer: NSObject, URLSessionDownloadDelegate, @unchecked Sendable {
    let limit: Int64
    let isFeed: Bool
    let progress: @Sendable (Double) -> Void

    init(limit: Int64, isFeed: Bool, progress: @escaping @Sendable (Double) -> Void = { _ in }) {
        self.limit = limit
        self.isFeed = isFeed
        self.progress = progress
    }

    static func allowedCDN(_ url: URL) -> Bool {
        url.scheme == "https" && url.host == "release-assets.githubusercontent.com"
            && url.user == nil && url.password == nil && url.port == nil && url.fragment == nil
            && url.path.hasPrefix("/github-production-release-asset/")
    }

    func urlSession(_ session: URLSession, task: URLSessionTask,
                    willPerformHTTPRedirection response: HTTPURLResponse, newRequest request: URLRequest,
                    completionHandler: @escaping (URLRequest?) -> Void) {
        guard !isFeed, response.url?.host == "github.com", let url = request.url, Self.allowedCDN(url)
        else { completionHandler(nil); return }
        completionHandler(request)
    }

    func urlSession(_ session: URLSession, downloadTask: URLSessionDownloadTask,
                    didWriteData bytesWritten: Int64, totalBytesWritten: Int64, totalBytesExpectedToWrite: Int64) {
        if totalBytesWritten > limit || totalBytesExpectedToWrite > limit {
            downloadTask.cancel()
        } else if totalBytesExpectedToWrite > 0 {
            progress(min(1, Double(totalBytesWritten) / Double(totalBytesExpectedToWrite)))
        }
    }

    func urlSession(_ session: URLSession, downloadTask: URLSessionDownloadTask,
                    didFinishDownloadingTo location: URL) {}

    func fetch(_ url: URL, to destination: URL) async throws {
        let config = URLSessionConfiguration.ephemeral
        config.httpCookieStorage = nil
        config.urlCredentialStorage = nil
        config.urlCache = nil
        config.timeoutIntervalForRequest = 20
        config.timeoutIntervalForResource = isFeed ? 30 : 600
        let session = URLSession(configuration: config)
        defer { session.invalidateAndCancel() }
        let (file, response) = try await session.download(from: url, delegate: self)
        guard let http = response as? HTTPURLResponse, http.statusCode == 200,
              let final = response.url, final == url || (!isFeed && Self.allowedCDN(final)),
              let size = try file.resourceValues(forKeys: [.fileSizeKey]).fileSize, size > 0, size <= limit
        else { throw UpdateFailure.invalidRelease }
        try FileManager.default.moveItem(at: file, to: destination)
    }

    static func check(current: String) async throws -> StandaloneRelease? {
        let file = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try await UpdateTransfer(limit: 1024 * 1024, isFeed: true).fetch(StandaloneRelease.feed, to: file)
        defer { try? FileManager.default.removeItem(at: file) }
        guard let tag = try StandaloneRelease.nextTag(Data(contentsOf: file), current: current)
        else { return nil }
        let checksum = try StandaloneRelease.asset(tag).appendingPathExtension("sha256")
        let hashFile = file.appendingPathExtension("sha256")
        try await UpdateTransfer(limit: 1024, isFeed: false).fetch(checksum, to: hashFile)
        defer { try? FileManager.default.removeItem(at: hashFile) }
        return try StandaloneRelease(tag: tag, checksum: Data(contentsOf: hashFile))
    }
}
