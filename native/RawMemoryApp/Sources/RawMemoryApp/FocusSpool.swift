import CryptoKit
import Darwin
import Foundation
import SQLite3

/// Private, device-local outbox. Only the sensor's serial I/O queue calls these methods.
/// Each append and acknowledgement is durable independently of the size of the backlog.
final class FocusSpool {
    struct Record {
        let seq: Int64
        let payload: [String: Any]
    }

    enum Failure: Error, Equatable {
        case invalidPath, invalidData, invalidPayload, damagedLegacy, storage(Int32)
    }

    private let root: URL
    private let directory: URL
    private let database: URL
    private var db: OpaquePointer?
    private var fileIdentity: stat?
    private var migrated = false
    private let onDamagedLegacy: () -> Void
    private var unwritten: [Data] = []
    private var pendingAck: Int64?

    init(dataDir: URL, onDamagedLegacy: @escaping () -> Void = {}) {
        root = dataDir
        self.onDamagedLegacy = onDamagedLegacy
        directory = dataDir.appendingPathComponent("focus-pending", isDirectory: true)
        database = directory.appendingPathComponent("queue.sqlite3")
    }

    deinit {
        sqlite3_close_v2(db)
    }

    /// Retain a failed write for retry. The sensor pauses new collection until flush succeeds.
    func append(_ payload: [String: Any]) throws {
        guard JSONSerialization.isValidJSONObject(payload), Self.hasEnvelope(payload),
              NativeFocusSensor.canReplay(payload),
              let data = try? JSONSerialization.data(withJSONObject: payload)
        else { throw Failure.invalidPayload }
        unwritten.append(data)
        try flush()
    }

    // Reject structurally invalid records before they can poison a Hub batch.
    // A well-formed old record may still be vetoed separately by the privacy gate.
    private static func hasEnvelope(_ p: [String: Any]) -> Bool {
        guard p["source"] as? String == "window", p["kind"] as? String == "window_focus",
              let start = p["t_start"] as? NSNumber, CFGetTypeID(start) == CFNumberGetTypeID(),
              !CFNumberIsFloatType(start), let timestamp = start as? Int64,
              let provenance = p["provenance"] as? [String: Any],
              let connector = provenance["connector"] as? String, (1...256).contains(connector.count),
              let source = provenance["source_id"] as? String, (1...512).contains(source.count),
              let context = p["context"] as? [String: Any], context["window_title"] is String,
              context["app_name"] is String, context["app_bundle"] is String,
              (p["privacy"] as? [String: Any])?["tier"] is String else { return false }
        if let end = p["t_end"] {
            guard let n = end as? NSNumber, CFGetTypeID(n) == CFNumberGetTypeID(), !CFNumberIsFloatType(n),
                  let t = n as? Int64, t >= timestamp else { return false }
        }
        return true
    }

    func flush() throws {
        guard !unwritten.isEmpty || pendingAck != nil else { return }
        try prepare()
        // A full disk can reject a new interval even after freeing acknowledged
        // pages. Commit the receipt first so an insert failure cannot undo it.
        if let seq = pendingAck {
            try transaction {
                let statement = try prepareStatement("DELETE FROM pending WHERE seq <= ?")
                defer { sqlite3_finalize(statement) }
                try check(sqlite3_bind_int64(statement, 1, seq))
                try check(sqlite3_step(statement), expected: SQLITE_DONE)
            }
            pendingAck = nil
        }
        guard !unwritten.isEmpty else { return }
        try transaction {
            for data in unwritten { try insert(data) }
        }
        unwritten.removeAll()
    }

    func head() throws -> [Record] {
        try flush()
        try prepare()
        let statement = try prepareStatement("SELECT seq, body FROM pending ORDER BY seq LIMIT 200")
        defer { sqlite3_finalize(statement) }
        var records: [Record] = []
        while true {
            let rc = sqlite3_step(statement)
            if rc == SQLITE_DONE { return records }
            guard rc == SQLITE_ROW else { throw Failure.storage(rc) }
            guard let bytes = sqlite3_column_blob(statement, 1) else { throw Failure.invalidData }
            let data = Data(bytes: bytes, count: Int(sqlite3_column_bytes(statement, 1)))
            guard let payload = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
                throw Failure.invalidData
            }
            records.append(Record(seq: sqlite3_column_int64(statement, 0), payload: payload))
        }
    }

    func acknowledge(through seq: Int64) throws {
        pendingAck = seq
        try flush()
    }

    private func check(_ rc: Int32, expected: Int32 = SQLITE_OK) throws {
        guard rc == expected else { throw Failure.storage(rc) }
    }

    private func execute(_ sql: String) throws {
        try check(sqlite3_exec(db, sql, nil, nil, nil))
    }

    private func prepareStatement(_ sql: String) throws -> OpaquePointer {
        var statement: OpaquePointer?
        try check(sqlite3_prepare_v2(db, sql, -1, &statement, nil))
        guard let statement else { throw Failure.invalidData }
        return statement
    }

    private func transaction(_ operation: () throws -> Void) throws {
        try execute("BEGIN IMMEDIATE")
        do {
            try operation()
            try execute("COMMIT")
        } catch {
            // SQLITE_FULL may already have rolled back the entire transaction.
            if sqlite3_get_autocommit(db) == 0 { try? execute("ROLLBACK") }
            throw error
        }
    }

    private func insert(_ data: Data) throws {
        let statement = try prepareStatement("INSERT INTO pending(body) VALUES (?)")
        defer { sqlite3_finalize(statement) }
        try data.withUnsafeBytes { bytes in
            try check(sqlite3_bind_blob64(statement, 1, bytes.baseAddress, UInt64(bytes.count), nil))
            defer { sqlite3_clear_bindings(statement) }
            try check(sqlite3_step(statement), expected: SQLITE_DONE)
        }
    }

    private func prepare() throws {
        try prepareDatabase()
        if !migrated {
            do { try importLegacy() }
            catch Failure.damagedLegacy {
                // Only a malformed archive is isolated. Keep it byte-for-byte at
                // its original location and try again on the next app launch.
                onDamagedLegacy()
            }
            migrated = true
        }
    }

    private func prepareDatabase() throws {
        // Foundation hides the /private prefix on macOS. SQLite NOFOLLOW checks
        // every component, so expand just the two system aliases, never user links.
        guard root.isFileURL, !root.pathComponents.contains(".."),
              let resolved = realpath(root.path, nil) else { throw Failure.invalidPath }
        defer { free(resolved) }
        let canonical = String(cString: resolved)
        let systemAlias = root.path.hasPrefix("/var/") || root.path.hasPrefix("/tmp/")
        guard canonical == root.path || (systemAlias && canonical == "/private" + root.path)
        else { throw Failure.invalidPath }
        var info = stat()
        guard lstat(root.path, &info) == 0, info.st_mode & S_IFMT == S_IFDIR,
              info.st_uid == geteuid() else { throw Failure.invalidPath }
        if db == nil, mkdir(directory.path, 0o700) != 0, errno != EEXIST { throw Failure.invalidPath }
        guard lstat(directory.path, &info) == 0, info.st_mode & S_IFMT == S_IFDIR,
              info.st_uid == geteuid(), info.st_mode & 0o777 == 0o700 else { throw Failure.invalidPath }
        if db == nil {
            let fd = open(database.path, O_CREAT | O_EXCL | O_RDWR | O_NOFOLLOW | O_CLOEXEC, 0o600)
            if fd >= 0 { close(fd) }
            else if errno != EEXIST { throw Failure.invalidPath }
        }
        for suffix in ["", "-journal", "-wal", "-shm"] {
            if lstat(database.path + suffix, &info) != 0 {
                if errno == ENOENT && !suffix.isEmpty { continue }
                throw Failure.invalidPath
            }
            guard info.st_mode & S_IFMT == S_IFREG, info.st_uid == geteuid(),
                  info.st_nlink == 1, info.st_mode & 0o777 == 0o600 else { throw Failure.invalidPath }
            if suffix.isEmpty {
                if let saved = fileIdentity, saved.st_dev != info.st_dev || saved.st_ino != info.st_ino {
                    throw Failure.invalidPath
                }
                fileIdentity = info
            }
        }
        if db == nil {
            do {
                let path = canonical + "/focus-pending/queue.sqlite3"
                try check(sqlite3_open_v2(path, &db, SQLITE_OPEN_READWRITE | SQLITE_OPEN_NOFOLLOW, nil))
                try check(sqlite3_busy_timeout(db, 200))
                // SQLite creates the rollback journal with the database's 0600 mode.
                // Bound page-cache memory during large imports and avoid disk temp files.
                try execute("""
                    PRAGMA trusted_schema=OFF;
                    PRAGMA temp_store=MEMORY;
                    PRAGMA journal_mode=DELETE;
                    PRAGMA synchronous=FULL;
                    PRAGMA fullfsync=ON;
                    PRAGMA secure_delete=ON;
                    PRAGMA cache_size=-512;
                    PRAGMA auto_vacuum=FULL;
                    CREATE TABLE IF NOT EXISTS pending(seq INTEGER PRIMARY KEY AUTOINCREMENT, body BLOB NOT NULL);
                    CREATE TABLE IF NOT EXISTS imports(digest BLOB PRIMARY KEY) WITHOUT ROWID;
                    """)
            } catch {
                sqlite3_close_v2(db)
                db = nil
                throw error
            }
        }
    }

    /// One transaction owns the imported rows and their receipt. A crash after commit
    /// but before unlinking the old file cannot duplicate a previously delivered batch.
    private func importLegacy() throws {
        let logs = root.appendingPathComponent("logs", isDirectory: true)
        let dir = open(logs.path, O_DIRECTORY | O_RDONLY | O_NOFOLLOW | O_CLOEXEC)
        if dir == -1, errno == ENOENT { return }
        guard dir >= 0 else { throw Failure.invalidPath }
        defer { close(dir) }
        let name = NativeFocusSensor.legacySpoolFilename
        let fd = openat(dir, name, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC)
        if fd == -1, errno == ENOENT { return }
        guard fd >= 0 else { throw Failure.invalidPath }
        let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        defer { try? handle.close() }
        var logsInfo = stat()
        guard fstat(dir, &logsInfo) == 0, logsInfo.st_uid == geteuid(),
              logsInfo.st_mode & 0o022 == 0 else { throw Failure.invalidPath }
        var original = stat()
        guard fstat(fd, &original) == 0, original.st_mode & S_IFMT == S_IFREG,
              original.st_uid == geteuid(), original.st_nlink == 1 else { throw Failure.invalidPath }
        var digest = SHA256()
        while let chunk = try handle.read(upToCount: 65536), !chunk.isEmpty { digest.update(data: chunk) }
        let receipt = Data(digest.finalize())
        try transaction {
            let mark = try prepareStatement("INSERT OR IGNORE INTO imports(digest) VALUES (?)")
            defer { sqlite3_finalize(mark) }
            try receipt.withUnsafeBytes { bytes in
                try check(sqlite3_bind_blob(mark, 1, bytes.baseAddress, Int32(bytes.count), nil))
                defer { sqlite3_clear_bindings(mark) }
                try check(sqlite3_step(mark), expected: SQLITE_DONE)
            }
            guard sqlite3_changes(db) > 0 else { return }
            try handle.seek(toOffset: 0)
            guard try importArray(handle) == receipt else { throw Failure.invalidData }
        }
        var current = stat()
        guard fstatat(dir, name, &current, AT_SYMLINK_NOFOLLOW) == 0,
              current.st_dev == original.st_dev, current.st_ino == original.st_ino,
              current.st_size == original.st_size,
              current.st_mtimespec.tv_sec == original.st_mtimespec.tv_sec,
              current.st_mtimespec.tv_nsec == original.st_mtimespec.tv_nsec,
              unlinkat(dir, name, 0) == 0 else { throw Failure.invalidPath }
    }

    /// Split the former top-level JSON array without materializing the full file or
    /// decoding individual strings ourselves. A malformed tail rolls back the import.
    private func importArray(_ handle: FileHandle) throws -> Data {
        enum Phase { case start, first, next, inside, separator, done }
        var state = Phase.start
        var depth = 0
        var quoted = false
        var escape = false
        var row = Data()
        var digest = SHA256()
        while let chunk = try handle.read(upToCount: 65536), !chunk.isEmpty {
            digest.update(data: chunk)
            for byte in chunk {
                if state == .inside {
                    row.append(byte)
                    guard row.count <= 4 * 1024 * 1024 else { throw Failure.damagedLegacy }
                    if quoted {
                        if escape { escape = false }
                        else if byte == 92 { escape = true }
                        else if byte == 34 { quoted = false }
                    } else if byte == 34 { quoted = true }
                    else if byte == 123 { depth += 1 }
                    else if byte == 125 {
                        depth -= 1
                        if depth == 0 {
                            try autoreleasepool {
                                guard let p = try? JSONSerialization.jsonObject(with: row) as? [String: Any],
                                      Self.hasEnvelope(p) else { throw Failure.damagedLegacy }
                                if NativeFocusSensor.canReplay(p) { try insert(row) }
                            }
                            state = .separator
                            row.removeAll(keepingCapacity: true)
                        }
                    }
                    continue
                }
                switch (state, byte) {
                case (_, 32), (_, 9), (_, 13), (_, 10): continue
                case (.start, 91): state = .first
                case (.first, 93), (.separator, 93): state = .done
                case (.separator, 44): state = .next
                case (.first, 123), (.next, 123):
                    state = .inside
                    depth = 1
                    row.append(byte)
                default: throw Failure.damagedLegacy
                }
            }
        }
        guard state == .done else { throw Failure.damagedLegacy }
        return Data(digest.finalize())
    }

    #if DEBUG
    func fullSyncEnabledForTest() throws -> Bool {
        try prepareDatabase()
        let query = try prepareStatement("PRAGMA fullfsync")
        defer { sqlite3_finalize(query) }
        return sqlite3_step(query) == SQLITE_ROW && sqlite3_column_int(query, 0) == 1
    }

    /// Exercise SQLite's own SQLITE_FULL rollback without filling the host volume.
    func limitPagesForTest(_ pages: Int) throws {
        try prepareDatabase()
        try execute("PRAGMA max_page_count=\(pages)")
    }
    #endif
}
