import Foundation

/// Downloaded audio on disk plus the SQLite index that describes it. Every
/// file arrives whole from a finished transfer, is verified in a staging
/// directory and only then becomes playable.
actor OfflineStore {
    static let shared = OfflineStore(directory: CodaPaths.applicationSupport.appendingPathComponent("Offline", isDirectory: true))

    nonisolated let directory: URL
    private let minimumFreeBytes: Int64
    private var database: OfflineAudioDatabase?
    /// Assets whose file is being moved into place, so two transfers of the
    /// same asset cannot race each other.
    private var importing: Set<String> = []
    private var leases: [UUID: String] = [:]
    private var validating: Set<String> = []
    private var downloadReservations: [String: Int64] = [:]
    private let validateAudio: @Sendable (URL, OfflineAudioDescriptor) async throws -> Void
    private let freeSpace: @Sendable (URL) throws -> Int64

    init(directory: URL, minimumFreeBytes: Int64? = nil,
         validateAudio: @escaping @Sendable (URL, OfflineAudioDescriptor) async throws -> Void = { url, descriptor in
             try await Task.detached(priority: .utility) { try OfflineAudioValidator.validate(url: url, descriptor: descriptor) }.value
         },
         freeSpace: @escaping @Sendable (URL) throws -> Int64 = { url in
             let values = try FileManager.default.attributesOfFileSystem(forPath: url.path)
             guard let free = values[.systemFreeSize] as? NSNumber else { throw OfflineAudioError.insufficientSpace }
             return free.int64Value
         }) {
        self.directory = directory
        self.validateAudio = validateAudio
        self.freeSpace = freeSpace
        #if os(macOS)
        self.minimumFreeBytes = max(0, minimumFreeBytes ?? 2_000_000_000)
        #else
        self.minimumFreeBytes = max(0, minimumFreeBytes ?? 1_000_000_000)
        #endif
    }

    func record(id: String) throws -> OfflineAudioRecord? { try preparedDatabase().record(id: id) }

    /// Quality rank in unified vocabulary: master/surround tiers
    /// fold into hires, because "always highest" requests
    /// jymaster while downloads are served (and stored) at most
    /// hires/lossless -- ranking the raw tiers made online
    /// playback reject its own download and re-resolve over the
    /// network on every play, and made a re-download never reuse
    /// the copy already on disk.
    nonisolated static func qualityRank(_ quality: String) -> Int? {
        guard let tier = AudioQuality(rawValue: quality) else { return nil }
        return AudioQuality.allCases.firstIndex(of: tier.unifiedTier)
    }

    /// Opens the index and runs launch recovery (orphan sweep,
    /// interrupted-verification recovery) ahead of first use, so the
    /// first tap does not pay the whole-library scan inside acquire.
    func prepare() throws { _ = try preparedDatabase() }

    /// Every song that still has audio here, or is about to; their metadata
    /// stays on disk while everything else is pruned.
    func metadataTrackIDs() throws -> [String: Set<Int>] {
        var result: [String: Set<Int>] = [:]
        for record in try preparedDatabase().allRecords() where record.state != .deleting {
            result[record.descriptor.identity.accountScope, default: []].insert(record.descriptor.identity.trackID)
        }
        return result
    }

    func storageFiles() throws -> [AudioStorageFile] {
        try preparedDatabase().allRecords().flatMap { record in
            [audioURL(record), stagingURL(record)].map { AudioStorageFile(url: $0, accountScope: record.descriptor.identity.accountScope) }
        }
    }

    /// Reserve disk for a transfer that has not landed yet, alongside every
    /// other transfer still in flight.
    func reserveDownload(token: String, bytes: Int64) throws {
        guard bytes >= 0 else { throw OfflineAudioError.insufficientSpace }
        try checkReservation(token: token, bytes: bytes)
        downloadReservations[token] = bytes
    }

    /// Track a transfer's remaining bytes as progress arrives.
    /// This used to only ever shrink the reservation: when the
    /// real total turned out larger than the descriptor promised
    /// (revised Content-Length, a bigger representation after a
    /// redirect), the extra bytes were never reserved and
    /// parallel transfers could overcommit the disk past the
    /// free-space floor. Growing re-checks the floor and throws
    /// so the caller can stop the transfer instead.
    func updateDownloadReservation(token: String, remainingBytes: Int64) throws {
        // An unknown token (reservation lost/released) must not
        // silently run unreserved: create it through the floor check.
        guard let existing = downloadReservations[token] else {
            try reserveDownload(token: token, bytes: max(0, remainingBytes))
            return
        }
        let bytes = max(0, remainingBytes)
        if bytes > existing { try checkReservation(token: token, bytes: bytes) }
        downloadReservations[token] = bytes
    }

    private func checkReservation(token: String, bytes: Int64) throws {
        // Overflow-safe: a hostile expected size near Int64.max
        // must read as "does not fit", not trap the subtraction.
        var others: Int64 = 0
        for (key, value) in downloadReservations where key != token {
            let (sum, overflow) = others.addingReportingOverflow(value)
            guard !overflow else { throw OfflineAudioError.insufficientSpace }
            others = sum
        }
        let free = try freeSpace(directory)
        guard free >= minimumFreeBytes,
              bytes <= free - minimumFreeBytes,
              others <= free - minimumFreeBytes - bytes
        else { throw OfflineAudioError.insufficientSpace }
    }

    func releaseDownloadReservation(token: String) { downloadReservations[token] = nil }

    func availableRecords(accountScope: String) async throws -> [OfflineAudioRecord] {
        let db = try preparedDatabase()
        var result: [OfflineAudioRecord] = []
        for record in try db.allRecords()
        where record.descriptor.identity.accountScope == accountScope && record.state == .complete {
            if let available = try await availableRecord(record, database: db) {
                result.append(available)
            }
        }
        return result
    }

    /// Same filtering as the whole-library scan, for one song only.
    func availableRecords(accountScope: String, trackID: Int) async throws -> [OfflineAudioRecord] {
        let db = try preparedDatabase()
        var result: [OfflineAudioRecord] = []
        for record in try db.records(scope: accountScope, trackID: trackID)
        where record.state == .complete {
            if let available = try await availableRecord(record, database: db) {
                result.append(available)
            }
        }
        return result
    }

    func reusableDescriptor(accountScope: String, trackID: Int, quality: String, retainingFor owner: String? = nil) async throws -> OfflineAudioDescriptor? {
        let db = try preparedDatabase()
        guard let requested = Self.qualityRank(quality) else { return nil }
        // Closest sufficient quality first: database order could
        // retain the hires copy for a standard request while a
        // standard copy sat beside it.
        let candidates = try db.records(scope: accountScope, trackID: trackID)
            .filter { $0.state == .complete }
            .sorted {
                let lhsRank = Self.qualityRank($0.descriptor.identity.quality) ?? -1
                let rhsRank = Self.qualityRank($1.descriptor.identity.quality) ?? -1
                if lhsRank != rhsRank { return lhsRank < rhsRank }
                // Deterministic tie-break: retain the smaller copy.
                if $0.descriptor.byteCount != $1.descriptor.byteCount {
                    return $0.descriptor.byteCount < $1.descriptor.byteCount
                }
                return $0.id < $1.id
            }
        for record in candidates {
            guard Self.supportsOfflineSource(record.descriptor.identity.source),
                  (Self.qualityRank(record.descriptor.identity.quality) ?? -1) >= requested else { continue }
            if var available = try await availableRecord(record, database: db) {
                if let owner { available.retainedBy.insert(owner); try db.save(available) }
                return available.descriptor
            }
        }
        return nil
    }

    /// Background URLSession already owns a whole temporary file. Move it onto
    /// this volume, verify it, then publish it.
    func importDownload(at url: URL, descriptor: OfflineAudioDescriptor) async throws {
        try descriptor.validate()
        let db = try preparedDatabase()
        let id = descriptor.identity.id
        guard !importing.contains(id), !validating.contains(id) else { throw OfflineAudioError.busy }
        importing.insert(id)
        defer { importing.remove(id) }
        var record: OfflineAudioRecord
        if let existing = try db.record(id: id) {
            guard existing.descriptor == descriptor else { throw OfflineAudioError.changedResource }
            // Removed while it plays: the file goes when playback lets go of it,
            // and this copy has to wait for that.
            guard existing.state != .deleting else { throw OfflineAudioError.busy }
            if existing.state == .complete {
                // A complete record whose file vanished or rotted
                // behind the app's back must not swallow this
                // fresh copy: returning success left the job
                // complete and the song unplayable offline.
                if try await availableRecord(existing, database: db) != nil { return }
                guard !leases.values.contains(id) else { throw OfflineAudioError.busy }
                guard let current = try db.record(id: id),
                      current.state != .deleting else { throw OfflineAudioError.busy }
                record = current
            } else {
                record = existing
            }
        } else {
            record = OfflineAudioRecord(descriptor: descriptor)
        }
        try makeDirectory(stagingURL(record).deletingLastPathComponent())
        try makeDirectory(audioURL(record).deletingLastPathComponent())
        guard try url.resourceValues(forKeys: [.fileSizeKey]).fileSize.map(Int64.init) == descriptor.byteCount else {
            throw OfflineAudioError.incomplete
        }
        // Whatever an earlier attempt left behind is replaced by this file.
        try removeFiles(record)
        try FileManager.default.moveItem(at: url, to: stagingURL(record))
        record.state = .verifying
        try db.save(record)
        try await verify(record, database: db)
    }

    private func verify(_ candidate: OfflineAudioRecord, database db: OfflineAudioDatabase) async throws {
        var record = candidate
        let id = record.id
        validating.insert(id)
        defer { validating.remove(id) }
        let staging = stagingURL(record)
        do {
            try await validateAudio(staging, record.descriptor)
            // Removal while verifying wins: the file is deleted, not published.
            guard let current = try db.record(id: id), current.state == .verifying else { throw CancellationError() }
            record = current
            try FileManager.default.moveItem(at: staging, to: audioURL(record))
            try protect(audioURL(record))
            record.state = .complete
            record.verifiedModificationDate = try audioURL(record).resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate
            try db.save(record)
        } catch {
            try removeFiles(record)
            guard let current = try db.record(id: id) else { throw error }
            record = current
            if record.retainedBy.isEmpty || record.state == .deleting {
                try db.remove(id: id)
            } else {
                // The download still wants this song; only its file is gone.
                record.state = .missing
                try db.save(record)
            }
            throw error
        }
    }

    func acquire(accountScope: String, trackID: Int, preferredQuality: String,
                 allowLowerQuality: Bool = true) async throws -> OfflinePlaybackLease? {
        let db = try preparedDatabase()
        let records = try playbackRecords(accountScope: accountScope, trackID: trackID, preferredQuality: preferredQuality)
        for candidate in records {
            if !allowLowerQuality {
                guard let requested = Self.qualityRank(preferredQuality),
                      let stored = Self.qualityRank(candidate.descriptor.identity.quality), stored >= requested else { continue }
            }
            guard var record = try await availableRecord(candidate, database: db) else { continue }
            record.lastPlayed = Date()
            try db.save(record)
            let token = UUID()
            leases[token] = record.id
            return OfflinePlaybackLease(token: token, descriptor: record.descriptor, url: audioURL(record))
        }
        return nil
    }

    private static func supportsOfflineSource(_ source: String) -> Bool {
        MusicProvider(rawValue: source)?.supportsDownloads == true
    }

    private func playbackRecords(accountScope: String, trackID: Int, preferredQuality: String) throws -> [OfflineAudioRecord] {
        try preparedDatabase().records(scope: accountScope, trackID: trackID)
            .filter { $0.state == .complete && Self.supportsOfflineSource($0.descriptor.identity.source) }
            .sorted {
                let lhs = $0.descriptor.identity.quality, rhs = $1.descriptor.identity.quality
                if (lhs == preferredQuality) != (rhs == preferredQuality) { return lhs == preferredQuality }
                let lhsRank = Self.qualityRank(lhs) ?? -1
                let rhsRank = Self.qualityRank(rhs) ?? -1
                if lhsRank != rhsRank { return lhsRank > rhsRank }
                if $0.descriptor.byteCount != $1.descriptor.byteCount {
                    return $0.descriptor.byteCount > $1.descriptor.byteCount
                }
                return $0.id < $1.id
            }
    }

    /// Completed assets are checked lazily here, so a file edited or truncated
    /// behind the app's back never plays; a full library rehash is unnecessary.
    private func availableRecord(_ candidate: OfflineAudioRecord, database db: OfflineAudioDatabase) async throws -> OfflineAudioRecord? {
        var record = candidate
        let url = audioURL(record)
        let values = try? url.resourceValues(forKeys: [.fileSizeKey, .contentModificationDateKey])
        do {
            guard values?.fileSize.map(Int64.init) == record.descriptor.byteCount else { throw OfflineAudioError.incomplete }
            if record.verifiedModificationDate == nil || values?.contentModificationDate != record.verifiedModificationDate {
                // Validation MD5-hashes and decodes the whole song.
                // It used to run synchronously inside this actor, so
                // one stale-mtime file blocked every other offline
                // acquire/release behind a full-song decode on the
                // start path. validateAudio already detaches.
                validating.insert(record.id)
                do {
                    try await validateAudio(url, record.descriptor)
                } catch {
                    validating.remove(record.id)
                    throw error
                }
                validating.remove(record.id)
                // The actor was reentrant during validation: a
                // removal may have won meanwhile. remove() defers
                // to validating, so finish its deletion here or
                // the .deleting record and file leak until relaunch.
                guard let current = try db.record(id: record.id),
                      current.state == .complete,
                      current.descriptor == record.descriptor else {
                    if let current = try db.record(id: record.id),
                       current.state == .deleting,
                       !leases.values.contains(current.id),
                       !importing.contains(current.id) {
                        try removeFiles(current)
                        try db.remove(id: current.id)
                    }
                    return nil
                }
                record = current
                record.verifiedModificationDate = values?.contentModificationDate
                try db.save(record)
            }
            return record
        } catch {
            guard let current = try db.record(id: record.id),
                  current.state == .complete else { return nil }
            record = current
            record.state = .missing
            try db.save(record)
            if !leases.values.contains(record.id) { try removeFiles(record) }
            return nil
        }
    }

    /// A file removed while it was playing is deleted once its last lease ends.
    func release(_ lease: OfflinePlaybackLease) throws {
        guard let id = leases.removeValue(forKey: lease.token), !leases.values.contains(id),
              let record = try preparedDatabase().record(id: id), record.state == .deleting else { return }
        try removeFiles(record)
        try preparedDatabase().remove(id: id)
    }

    func retain(id: String, owner: String) throws {
        let db = try preparedDatabase()
        guard !owner.isEmpty, var record = try db.record(id: id), record.state == .complete else { throw OfflineAudioError.unavailable }
        record.retainedBy.insert(owner)
        try db.save(record)
    }

    /// Dropping the last owner deletes the file: nothing keeps audio that no
    /// download refers to any more.
    func removeRetention(id: String, owner: String) throws {
        let db = try preparedDatabase()
        guard var record = try db.record(id: id) else { return }
        record.retainedBy.remove(owner)
        try db.save(record)
        if record.retainedBy.isEmpty { try remove(id: id) }
    }

    /// Deletion intent is durable. A verification still running cannot
    /// resurrect the entry.
    func remove(id: String) throws {
        let db = try preparedDatabase()
        guard var record = try db.record(id: id) else { return }
        guard record.retainedBy.isEmpty else { throw OfflineAudioError.retained }
        record.state = .deleting
        try db.save(record)
        guard !leases.values.contains(id), !validating.contains(id), !importing.contains(id) else { return }
        try removeFiles(record)
        try db.remove(id: id)
    }

    /// Explicit removal from the device clears all download owners for the
    /// selected songs. Commit deletion intent once before touching their files.
    func removeDownloads(trackIDs: Set<Int>, accountScope: String) throws {
        let db = try preparedDatabase()
        var records = try db.allRecords().filter {
            $0.descriptor.identity.accountScope == accountScope && trackIDs.contains($0.descriptor.identity.trackID)
        }
        try db.transaction {
            for i in records.indices {
                records[i].retainedBy.removeAll()
                records[i].state = .deleting
                try db.save(records[i])
            }
        }
        var removed: [String] = []
        var failure: Error?
        for record in records {
            guard !leases.values.contains(record.id), !validating.contains(record.id), !importing.contains(record.id) else { continue }
            do { try removeFiles(record); removed.append(record.id) }
            catch { failure = error }
        }
        try db.transaction { for id in removed { try db.remove(id: id) } }
        if let failure { throw failure }
    }

    /// Audio no download owns. Earlier builds kept such files as a playback
    /// cache; they go once the download catalog has claimed what it recognises.
    /// `keeping` names assets a job still refers to, retained or not.
    func removeUnretained(keeping: Set<String> = []) throws {
        for record in try preparedDatabase().allRecords()
        where record.retainedBy.isEmpty && record.state != .deleting && !keeping.contains(record.id) {
            guard !importing.contains(record.id), !validating.contains(record.id) else { continue }
            try remove(id: record.id)
        }
    }

    private func preparedDatabase() throws -> OfflineAudioDatabase {
        if let database { return database }
        try makeDirectory(directory)
        let db = try OfflineAudioDatabase(url: directory.appendingPathComponent("index.sqlite"))
        try migrateLegacyIdentities(database: db)
        // Recover interrupted verifications and discard deletion tombstones.
        for var record in try db.allRecords() {
            switch record.state {
            case .deleting:
                try removeFiles(record)
                try db.remove(id: record.id)
            case .verifying:
                let final = audioURL(record)
                let candidate = FileManager.default.fileExists(atPath: final.path) ? final : stagingURL(record)
                do {
                    try OfflineAudioValidator.validate(url: candidate, descriptor: record.descriptor)
                    if candidate != final { try FileManager.default.moveItem(at: candidate, to: final) }
                    try protect(final)
                    record.state = .complete
                    record.verifiedModificationDate = try final.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate
                    try db.save(record)
                } catch {
                    try removeFiles(record)
                    if record.retainedBy.isEmpty { try db.remove(id: record.id) }
                    else {
                        record.state = .missing
                        try db.save(record)
                    }
                }
            case .partial:
                // Streamed partial files from earlier builds are never resumed.
                try removeFiles(record)
                if record.retainedBy.isEmpty { try db.remove(id: record.id) }
                else {
                    record.state = .missing
                    try db.save(record)
                }
            case .complete, .missing:
                break
            }
        }
        try removeOrphans(database: db)
        database = db
        return db
    }

    /// Records written before MD5 normalization may sit under the
    /// uppercase-MD5 identity (row id and file name), possibly
    /// alongside a lowercase twin of the same asset. Fold them
    /// into the normalized identity: move the file, merge owners,
    /// drop the legacy row. Without this the normalized record
    /// pointed at a missing file and the orphan sweep deleted
    /// the real one.
    private func migrateLegacyIdentities(database db: OfflineAudioDatabase) throws {
        var mergedByID: [String: OfflineAudioRecord] = [:]
        for record in try db.allRecords() {
            let legacyID = record.descriptor.identity.legacyUppercaseID
            if legacyID != record.id {
                for (legacyURL, currentURL) in [
                    (audioURL(record, id: legacyID), audioURL(record)),
                    (stagingURL(record, id: legacyID), stagingURL(record)),
                ] where FileManager.default.fileExists(atPath: legacyURL.path)
                    && !FileManager.default.fileExists(atPath: currentURL.path) {
                    try makeDirectory(currentURL.deletingLastPathComponent())
                    try FileManager.default.moveItem(at: legacyURL, to: currentURL)
                }
                try db.remove(id: legacyID)
            }
            if var existing = mergedByID[record.id] {
                existing.retainedBy.formUnion(record.retainedBy)
                if existing.state != .complete, record.state == .complete {
                    existing.state = .complete
                    existing.verifiedModificationDate = record.verifiedModificationDate
                }
                existing.lastPlayed = [existing.lastPlayed, record.lastPlayed]
                    .compactMap { $0 }.max()
                mergedByID[record.id] = existing
                try db.save(existing)
            } else {
                mergedByID[record.id] = record
                if legacyID != record.id { try db.save(record) }
            }
        }
    }

    private func removeOrphans(database: OfflineAudioDatabase) throws {
        guard let files = FileManager.default.enumerator(at: directory, includingPropertiesForKeys: [.isRegularFileKey],
                                                         options: [.skipsHiddenFiles]) else { return }
        // One index read for the whole sweep; a record(id:) query per
        // file made first launch quadratic in library size.
        let knownIDs = Set(try database.allRecords().map(\.id))
        for case let url as URL in files {
            guard ["audio", "staging"].contains(url.deletingLastPathComponent().lastPathComponent),
                  (try url.resourceValues(forKeys: [.isRegularFileKey])).isRegularFile == true else { continue }
            let id = url.deletingPathExtension().lastPathComponent
            guard id.count == 64, id.allSatisfy({ $0.isASCII && $0.isHexDigit }), !knownIDs.contains(id) else { continue }
            try FileManager.default.removeItem(at: url)
        }
    }

    private func audioURL(_ record: OfflineAudioRecord, id: String? = nil) -> URL {
        directory.appendingPathComponent(record.descriptor.identity.scopeDirectory)
            .appendingPathComponent("audio/\(id ?? record.id).\(record.descriptor.identity.format.rawValue)")
    }

    private func stagingURL(_ record: OfflineAudioRecord, id: String? = nil) -> URL {
        directory.appendingPathComponent(record.descriptor.identity.scopeDirectory)
            .appendingPathComponent("staging/\(id ?? record.id).\(record.descriptor.identity.format.rawValue)")
    }

    private func removeFiles(_ record: OfflineAudioRecord) throws {
        for url in [stagingURL(record), audioURL(record)] where FileManager.default.fileExists(atPath: url.path) {
            try FileManager.default.removeItem(at: url)
        }
    }

    private func makeDirectory(_ url: URL) throws {
        try FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
        try protect(url)
    }

    private func protect(_ url: URL) throws {
        var url = url
        var values = URLResourceValues()
        values.isExcludedFromBackup = true
        try url.setResourceValues(values)
        #if os(iOS)
        try FileManager.default.setAttributes([.protectionKey: FileProtectionType.completeUntilFirstUserAuthentication], ofItemAtPath: url.path)
        #endif
    }
}
