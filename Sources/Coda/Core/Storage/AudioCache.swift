import Foundation

enum AudioCacheSource: Codable, Equatable, Sendable {
    case netease
    case unblock(String)
}

struct AudioCacheMetadata: Codable, Equatable, Sendable {
    let trackID: Int
    let requestedQuality: String
    let servedQuality: String?
    let source: AudioCacheSource
    let contentType: String?
    let fileName: String
    let byteCount: Int64
    let completedAt: Date
    /// Bits per second the source reported for this stream; absent in older
    /// entries and when the source reported none.
    var servedBitrate: Int? = nil
}

struct AudioCacheEntry: Sendable {
    let fileURL: URL
    let metadata: AudioCacheMetadata
}

/// An entry plus the lease protecting it, taken in one actor turn:
/// entry-then-retain as two hops left a window where a concurrent
/// enforce could evict the file the player was about to open, and
/// queued the start path behind whatever the actor did in between.
struct AudioCacheRetainedEntry: Sendable {
    let entry: AudioCacheEntry
    let leaseID: UUID
}

struct AudioCacheWriteSession: Sendable {
    let id: UUID
    let partialFileURL: URL
    let finalFileURL: URL
    let trackID: Int
    let requestedQuality: String
    let servedQuality: String?
    let source: AudioCacheSource
    let maximumBytes: Int64
    var servedBitrate: Int? = nil
}

enum AudioCacheCommitResult: Sendable {
    case retained(entry: AudioCacheEntry, leaseID: UUID)
    /// The cache must not retain this entry, but its partial file remains
    /// available until the resource loader switches to direct streaming.
    case deferredDiscard
    /// The latest cache limit rejects this entry, but its partial file remains
    /// available until the resource loader switches to direct streaming.
    case rejectedForCurrentLimit
}

enum AudioCacheError: LocalizedError, Equatable {
    case emptyFile
    case incompleteFile
    case invalidFileName
    case missingWriteSession
    case writeFileCreationFailed(URL)

    var errorDescription: String? {
        switch self {
        case .emptyFile:
            return "Audio cache rejected an empty response."
        case .incompleteFile:
            return "Audio cache rejected a file whose size does not match its byte count."
        case .invalidFileName:
            return "Audio cache metadata contains an invalid file name."
        case .missingWriteSession:
            return "Audio cache write session is no longer active."
        case .writeFileCreationFailed(let url):
            return "Audio cache could not create \(url.lastPathComponent)."
        }
    }
}

/// Disk-backed, size-bounded audio cache. Completed entries are keyed by track
/// id, while their metadata preserves the requested quality and the source
/// the file came from.
actor AudioCache {
    static let shared = AudioCache()

    /// Tier order for served-vs-requested comparisons; unknown
    /// labels rank below every known tier, so an unrecognised
    /// served quality never meets a known request. Master/surround
    /// tiers rank as the unified highest tier: "always highest"
    /// asks for jymaster but sources serve at most hires
    /// (flac24bit), so ranking jymaster above hires made every
    /// hires entry written under another request miss forever.
    nonisolated static func qualityRank(_ quality: String) -> Int {
        guard let tier = AudioQuality(rawValue: quality) else { return -1 }
        return AudioQuality.allCases.firstIndex(of: tier.unifiedTier) ?? -1
    }
    /// Automatic playback buffering is deliberately small. Manual downloads use
    /// their own storage and are not governed by this limit.
    static let defaultMaximumSizeMB = 100
    /// The pre-automatic-cache default used by released builds. It is retained
    /// only so SettingsManager can migrate that untouched default safely.
    static let legacyDefaultMaximumSizeMB = 500
    static let automaticMaximumSizeMB = 256
    static let automaticPlaybackEntryMaximumBytes: Int64 = 64_000_000

    /// A completed entry older than this is a temporary buffer, not
    /// something to keep: the player purges it on launch. The age is
    /// measured from `AudioCacheMetadata.completedAt` (when the file
    /// finished downloading), not the file modification date — reads
    /// touch the mtime, so it cannot tell age.
    static let temporaryEntryMaxAge: TimeInterval = 24 * 60 * 60

    private let fileManager: FileManager
    private let cacheDirectory: URL
    private let partialDirectory: URL
    private var activeWrites: [UUID: AudioCacheWriteSession] = [:]
    private var clearAfterWrite: Set<UUID> = []
    private var leases: [UUID: URL] = [:]
    private var clearAfterRelease: Set<URL> = []
    private var maximumSizeMB = AudioCache.defaultMaximumSizeMB

    /// Bytes for a megabyte limit, clamped so a corrupt/huge
    /// setting cannot overflow Int64 in the multiplication.
    nonisolated static func bytes(forMaximumSizeMB megabytes: Int) -> Int64 {
        Int64(min(max(megabytes, 0), 1_000_000)) * 1_000_000
    }

    /// Track ids exempt from expiry and (until nothing else is left) from
    /// size eviction — the device-local liked tracks
    /// (`ImunLikedTracks`). Owners of the liked set keep this current via
    /// `setProtectedTrackIDs`; the cache never reads liked state itself.
    private var protectedTrackIDs: Set<Int> = []
    private var directoriesEnsured = false
    private var lastPartialCleanup: Date?
    /// Set when a commit may have pushed the cache over its limit;
    /// release() only pays the full-directory enforce scan then (or
    /// when the limit changed), not on every track switch.
    private var enforceDirty = false
    private var lastEnforcedBytes: Int64?

    /// Where the cache lives, for storage accounting.
    nonisolated var directory: URL { cacheDirectory }

    init(cacheDirectory: URL? = nil, fileManager: FileManager = .default) {
        self.fileManager = fileManager
        self.cacheDirectory = cacheDirectory ?? fileManager.urls(
            for: .cachesDirectory, in: .userDomainMask
        )[0].appendingPathComponent(CodaIdentity.namespace + "/audio", isDirectory: true)
        partialDirectory = self.cacheDirectory.appendingPathComponent("partial", isDirectory: true)
    }

    func entry(
        for trackID: Int,
        requestedQuality: String,
        requiresServedQuality: Bool = false
    ) throws -> AudioCacheEntry? {
        guard let entry = try loadEntry(trackID: trackID) else { return nil }
        // Key match, or the stored file is exactly the requested
        // tier by served rank (written under a lower request, served
        // higher -- asking for that tier now must not re-download
        // it). Served *above* the request is not a hit: after a
        // quality downgrade the cached lossless file kept playing
        // while the menu showed the lower tier checked.
        let keyMatches = entry.metadata.requestedQuality == requestedQuality
        let servedMeetsRequest = entry.metadata.servedQuality.map {
            Self.qualityRank($0) >= 0
                && Self.qualityRank($0) == Self.qualityRank(requestedQuality)
        } ?? false
        guard keyMatches || servedMeetsRequest else { return nil }
        // requiresServedQuality needs no extra gate beyond the
        // key/exact-tier match above: an entry written for this
        // exact request is the best tier that request produced
        // (always-highest asks for jymaster and may legitimately
        // be served lossless, or no tier token at all), and
        // rejecting it re-resolved the same song on every play
        // while the prefetcher counted it cached and never
        // refilled. An entry from another request only hits when
        // its served tier is exactly the requested tier.
        _ = requiresServedQuality
        // LRU bookkeeping must not fail a playable hit (read-only
        // volume, vanished mtime): touch is best-effort.
        try? touch(entry.fileURL)
        return entry
    }

    /// Drops one track's entry (a spoken notice or corrupt file the
    /// player rejected): without this the same bad copy was retried
    /// on every play. A leased file is removed on release instead.
    func evict(trackID: Int) throws {
        guard let entry = try loadEntry(trackID: trackID) else { return }
        if leases.values.contains(entry.fileURL) {
            clearAfterRelease.insert(entry.fileURL)
            // Metadata goes now so no new reader finds the entry.
            let metadataURL = metadataURL(for: trackID)
            if fileManager.fileExists(atPath: metadataURL.path) {
                try fileManager.removeItem(at: metadataURL)
            }
        } else {
            try removeEntry(entry)
        }
    }

    func fallbackEntry(for trackID: Int) throws -> AudioCacheEntry? {
        guard let entry = try loadEntry(trackID: trackID) else { return nil }
        try? touch(entry.fileURL)
        return entry
    }

    func entryAndRetain(
        for trackID: Int,
        requestedQuality: String,
        requiresServedQuality: Bool = false
    ) throws -> AudioCacheRetainedEntry? {
        guard let entry = try entry(
            for: trackID, requestedQuality: requestedQuality,
            requiresServedQuality: requiresServedQuality) else { return nil }
        return AudioCacheRetainedEntry(entry: entry, leaseID: retain(entry))
    }

    func fallbackEntryAndRetain(for trackID: Int) throws -> AudioCacheRetainedEntry? {
        guard let entry = try fallbackEntry(for: trackID) else { return nil }
        return AudioCacheRetainedEntry(entry: entry, leaseID: retain(entry))
    }

    /// Tracks with a complete cached copy this player may use, for offline
    /// availability; the same rule as `fallbackEntry`.
    func cachedTrackIDs() throws -> Set<Int> {
        Set(try completedEntries().map(\.metadata.trackID))
    }

    func retain(_ entry: AudioCacheEntry) -> UUID {
        let leaseID = UUID()
        leases[leaseID] = entry.fileURL
        return leaseID
    }

    func release(_ leaseID: UUID) throws {
        guard let fileURL = leases.removeValue(forKey: leaseID) else { return }
        if !leases.values.contains(fileURL), clearAfterRelease.remove(fileURL) != nil {
            try removeCompletedFile(at: fileURL)
        }
        // Enforce is a full scan (listdir + decode every metadata +
        // stat every file) on this actor; running it on every track
        // switch queued the next song's cache lookup behind it even
        // when nothing had been written since the last enforce.
        let limit = Self.bytes(forMaximumSizeMB: maximumSizeMB)
        if enforceDirty || lastEnforcedBytes != limit {
            try enforce(maximumBytes: limit)
        }
    }

    func beginWrite(
        trackID: Int,
        requestedQuality: String,
        servedQuality: String?,
        source: AudioCacheSource,
        servedBitrate: Int? = nil,
        fileExtension: String,
        maximumSizeMB: Int,
        maximumEntryBytes: Int64? = nil
    ) throws -> AudioCacheWriteSession {
        self.maximumSizeMB = max(maximumSizeMB, 0)
        try ensureDirectories()
        // Partial cleanup scans the partial directory; beginWrite is
        // on the install path (and every prefetch), so sweep at most
        // every five minutes instead of per write.
        if lastPartialCleanup.map({ Date().timeIntervalSince($0) > 300 }) ?? true {
            try removeInactivePartialFiles()
            lastPartialCleanup = Date()
        }
        let id = UUID()
        let normalizedFileExtension = try sanitizedFileExtension(fileExtension)
        let totalMaximumBytes = Self.bytes(forMaximumSizeMB: self.maximumSizeMB)
        let entryMaximumBytes = maximumEntryBytes.map { max($0, 0) }
        let sessionMaximumBytes = min(totalMaximumBytes, entryMaximumBytes ?? totalMaximumBytes)
        let partialFileURL = partialDirectory.appendingPathComponent("\(id.uuidString).part")
        guard fileManager.createFile(atPath: partialFileURL.path, contents: nil) else {
            throw AudioCacheError.writeFileCreationFailed(partialFileURL)
        }
        let session = AudioCacheWriteSession(
            id: id,
            partialFileURL: partialFileURL,
            finalFileURL: cacheDirectory.appendingPathComponent(
                "\(trackID)-\(id.uuidString).\(normalizedFileExtension)"
            ),
            trackID: trackID,
            requestedQuality: requestedQuality,
            servedQuality: servedQuality,
            source: source,
            maximumBytes: sessionMaximumBytes,
            servedBitrate: servedBitrate
        )
        activeWrites[id] = session
        return session
    }

    func commitAndRetain(
        _ session: AudioCacheWriteSession,
        byteCount: Int64,
        contentType: String?,
        fileExtension: String? = nil
    ) throws -> AudioCacheCommitResult {
        // Use the stored session, not the caller's copy: a same-id
        // forged session could otherwise move an arbitrary file
        // into the cache under another track.
        guard let session = activeWrites[session.id] else {
            throw AudioCacheError.missingWriteSession
        }
        guard byteCount > 0 else {
            activeWrites.removeValue(forKey: session.id)
            clearAfterWrite.remove(session.id)
            try removePartialFile(at: session.partialFileURL)
            throw AudioCacheError.emptyFile
        }
        guard !clearAfterWrite.contains(session.id) else {
            return .deferredDiscard
        }
        guard byteCount <= session.maximumBytes,
              byteCount <= Self.bytes(forMaximumSizeMB: maximumSizeMB) else {
            return .rejectedForCurrentLimit
        }
        // The metadata byte count is what loadEntry later trusts;
        // a caller measuring a truncated transfer (or a write that
        // silently dropped bytes) must not publish it as complete.
        guard (try? fileSize(of: session.partialFileURL)) == byteCount else {
            activeWrites.removeValue(forKey: session.id)
            clearAfterWrite.remove(session.id)
            try removePartialFile(at: session.partialFileURL)
            throw AudioCacheError.incompleteFile
        }
        activeWrites.removeValue(forKey: session.id)
        clearAfterWrite.remove(session.id)

        try ensureDirectories()
        let finalFileURL: URL
        if let fileExtension {
            finalFileURL = session.finalFileURL.deletingPathExtension()
                .appendingPathExtension(try sanitizedFileExtension(fileExtension))
        } else {
            finalFileURL = session.finalFileURL
        }
        let fileName = finalFileURL.lastPathComponent
        let previousEntry = try loadEntry(trackID: session.trackID)

        try fileManager.moveItem(at: session.partialFileURL, to: finalFileURL)
        let metadata = AudioCacheMetadata(
            trackID: session.trackID,
            requestedQuality: session.requestedQuality,
            servedQuality: session.servedQuality,
            source: session.source,
            contentType: contentType,
            fileName: fileName,
            byteCount: byteCount,
            completedAt: .now,
            servedBitrate: session.servedBitrate
        )
        do {
            try JSONEncoder().encode(metadata).write(
                to: metadataURL(for: session.trackID), options: .atomic
            )
        } catch {
            do {
                try fileManager.removeItem(at: finalFileURL)
            } catch {
                print("Audio cache could not remove incomplete entry: \(error)")
            }
            throw error
        }

        if let previousEntry, previousEntry.fileURL != finalFileURL {
            if leases.values.contains(previousEntry.fileURL) {
                clearAfterRelease.insert(previousEntry.fileURL)
            } else {
                try removeFileIfPresent(at: previousEntry.fileURL)
            }
        }
        let entry = AudioCacheEntry(fileURL: finalFileURL, metadata: metadata)
        let leaseID = retain(entry)
        enforceDirty = true
        do {
            try enforce(maximumBytes: Self.bytes(forMaximumSizeMB: maximumSizeMB))
        } catch {
            print("Audio cache committed a track but could not enforce its size limit: \(error)")
        }
        return .retained(entry: entry, leaseID: leaseID)
    }

    func discard(_ session: AudioCacheWriteSession) throws {
        guard let stored = activeWrites.removeValue(forKey: session.id) else { return }
        clearAfterWrite.remove(session.id)
        try removePartialFile(at: stored.partialFileURL)
    }

    func enforce(maximumSizeMB: Int) throws {
        self.maximumSizeMB = max(maximumSizeMB, 0)
        try enforce(maximumBytes: Self.bytes(forMaximumSizeMB: self.maximumSizeMB))
    }

    /// Replaces the set of track ids exempt from expiry and size eviction.
    func setProtectedTrackIDs(_ ids: Set<Int>) {
        protectedTrackIDs = ids
    }

    /// Removes completed entries older than `maxAge`, except protected and
    /// in-use (leased) ones. Returns how many entries were removed.
    /// Leased entries are skipped, not deferred: a track playing right now
    /// keeps its file, and the next launch purge picks it up if it is
    /// still expired then. Partial (incomplete) files are not entries and
    /// are untouched here; `removeInactivePartialFiles` handles those.
    @discardableResult
    func purgeExpired(maxAge: TimeInterval = temporaryEntryMaxAge) throws -> Int {
        let cutoff = Date().addingTimeInterval(-maxAge)
        var removed = 0
        for entry in try completedEntries() {
            guard entry.metadata.completedAt < cutoff,
                  !protectedTrackIDs.contains(entry.metadata.trackID),
                  !leases.values.contains(entry.fileURL) else { continue }
            try removeEntry(entry)
            removed += 1
        }
        return removed
    }

    /// Removes oversized automatic playback entries left by older releases.
    /// Downloads live in a separate store, so this migration only affects the
    /// bounded song cache. A file currently being decoded remains until its
    /// lease is released.
    @discardableResult
    func purgeOversizedEntries(maximumBytes: Int64 = automaticPlaybackEntryMaximumBytes) throws -> Int {
        guard maximumBytes >= 0 else { return 0 }
        var removed = 0
        for entry in try completedEntries() {
            guard entry.metadata.byteCount > maximumBytes,
                  !protectedTrackIDs.contains(entry.metadata.trackID),
                  !leases.values.contains(entry.fileURL) else { continue }
            try removeEntry(entry)
            removed += 1
        }
        return removed
    }

    /// Launch maintenance in one directory scan. The player used to
    /// queue purgeOversizedEntries + purgeExpired + enforce back to
    /// back, each listdir-ing and decoding every metadata file on
    /// this actor, so the first tap's entry lookup waited behind
    /// three full scans.
    func launchMaintenance(
        protectedTrackIDs: Set<Int>,
        automatic: Bool,
        maximumSizeMB: Int
    ) throws {
        self.protectedTrackIDs = protectedTrackIDs
        self.maximumSizeMB = max(maximumSizeMB, 0)
        let cutoff = Date().addingTimeInterval(-Self.temporaryEntryMaxAge)
        var survivors: [AudioCacheEntry] = []
        for entry in try completedEntries() {
            let leased = leases.values.contains(entry.fileURL)
            let protected = protectedTrackIDs.contains(entry.metadata.trackID)
            let oversized = automatic
                && entry.metadata.byteCount > Self.automaticPlaybackEntryMaximumBytes
            let expired = entry.metadata.completedAt < cutoff
            if !leased, !protected, oversized || expired {
                try removeEntry(entry)
            } else {
                survivors.append(entry)
            }
        }
        try enforce(
            maximumBytes: Self.bytes(forMaximumSizeMB: self.maximumSizeMB),
            entries: survivors)
    }

    func usage() throws -> CacheUsage {
        try removeInactivePartialFiles()
        let entries = try completedEntries()
        return CacheUsage(bytes: try entries.reduce(into: Int64(0)) { total, entry in
            total += try allocatedSize(of: entry.fileURL)
        })
    }

    func clear() throws {
        try ensureDirectories()
        let entries = try completedEntries()
        for entry in entries {
            if leases.values.contains(entry.fileURL) {
                clearAfterRelease.insert(entry.fileURL)
                // Metadata goes now (as in evict): leaving it made
                // the cleared song still count as cached and stay
                // playable until its lease happened to release.
                let metadataURL = metadataURL(for: entry.metadata.trackID)
                if fileManager.fileExists(atPath: metadataURL.path) {
                    try fileManager.removeItem(at: metadataURL)
                }
            } else {
                try removeEntry(entry)
            }
        }

        clearAfterWrite.formUnion(activeWrites.keys)
        enforceDirty = false
        let partialFiles = try fileManager.contentsOfDirectory(
            at: partialDirectory,
            includingPropertiesForKeys: nil
        )
        let activeNames = activePartialFileNames()
        for partialFile in partialFiles
        where !activeNames.contains(partialFile.lastPathComponent) {
            try fileManager.removeItem(at: partialFile)
        }
    }

    private func enforce(maximumBytes: Int64) throws {
        try enforce(maximumBytes: maximumBytes, entries: try completedEntries())
    }

    private func enforce(maximumBytes: Int64, entries completed: [AudioCacheEntry]) throws {
        let entries = try completed.map { entry in
            (entry, try allocatedSize(of: entry.fileURL), try modificationDate(of: entry.fileURL))
        }
        var bytes = entries.reduce(into: Int64(0)) { $0 += $1.1 }
        // Liked entries are evicted last: first drop everything else,
        // oldest first; only if still over budget, drop liked entries the
        // same way. Leased files are never evicted in either pass.
        // (An entry older than `temporaryEntryMaxAge` is normally already
        // gone — `purgeExpired` runs on launch — so this pass only matters
        // for entries that aged past a day inside one session.)
        let ordered = entries.sorted(by: { $0.2 < $1.2 })
        for (entry, entryBytes, _) in ordered where bytes > maximumBytes {
            guard !protectedTrackIDs.contains(entry.metadata.trackID),
                  !leases.values.contains(entry.fileURL) else { continue }
            try removeEntry(entry)
            bytes -= entryBytes
        }
        for (entry, entryBytes, _) in ordered where bytes > maximumBytes {
            guard protectedTrackIDs.contains(entry.metadata.trackID),
                  !leases.values.contains(entry.fileURL) else { continue }
            try removeEntry(entry)
            bytes -= entryBytes
        }
        enforceDirty = false
        lastEnforcedBytes = maximumBytes
    }

    private func ensureDirectories() throws {
        // Called on every loadEntry/beginWrite/completedEntries; the
        // directories do not move during the process lifetime.
        if directoriesEnsured,
           fileManager.fileExists(atPath: partialDirectory.path) { return }
        try fileManager.createDirectory(at: cacheDirectory, withIntermediateDirectories: true)
        try fileManager.createDirectory(at: partialDirectory, withIntermediateDirectories: true)
        directoriesEnsured = true
    }

    private func loadEntry(trackID: Int) throws -> AudioCacheEntry? {
        try ensureDirectories()
        let metadataURL = metadataURL(for: trackID)
        guard fileManager.fileExists(atPath: metadataURL.path) else { return nil }
        let metadata: AudioCacheMetadata
        do {
            metadata = try JSONDecoder().decode(
                AudioCacheMetadata.self,
                from: Data(contentsOf: metadataURL)
            )
        } catch {
            try fileManager.removeItem(at: metadataURL)
            print("Audio cache removed invalid metadata for track \(trackID): \(error)")
            return nil
        }
        guard metadata.byteCount > 0 else {
            // An empty file with a zero byte count satisfied the
            // size check below and was served as a complete song.
            try fileManager.removeItem(at: metadataURL)
            print("Audio cache removed empty metadata for track \(trackID)")
            return nil
        }
        guard metadata.trackID == trackID else {
            try fileManager.removeItem(at: metadataURL)
            print("Audio cache removed metadata stored under the wrong track id: \(trackID)")
            return nil
        }
        let fileURL: URL
        do {
            fileURL = try completedFileURL(for: metadata)
        } catch {
            try fileManager.removeItem(at: metadataURL)
            print("Audio cache removed invalid metadata for track \(trackID): \(error)")
            return nil
        }
        guard fileManager.fileExists(atPath: fileURL.path) else {
            try fileManager.removeItem(at: metadataURL)
            return nil
        }
        let entry = AudioCacheEntry(fileURL: fileURL, metadata: metadata)
        guard try fileSize(of: fileURL) == metadata.byteCount else {
            if leases.values.contains(fileURL) {
                // Never delete a file out from under its reader
                // (completedEntries already exempts leased files);
                // drop the metadata and delete on release.
                clearAfterRelease.insert(fileURL)
                try fileManager.removeItem(at: metadataURL)
            } else {
                try removeEntry(entry)
            }
            print("Audio cache removed an incomplete file for track \(trackID).")
            return nil
        }
        return entry
    }

    private func completedEntries() throws -> [AudioCacheEntry] {
        try ensureDirectories()
        let cacheContents = try fileManager.contentsOfDirectory(
            at: cacheDirectory,
            includingPropertiesForKeys: [.isDirectoryKey]
        )
        let metadataFiles = cacheContents.filter { $0.pathExtension.lowercased() == "json" }
        var entries: [AudioCacheEntry] = []
        for metadataFile in metadataFiles {
            do {
                let metadata = try JSONDecoder().decode(
                    AudioCacheMetadata.self,
                    from: Data(contentsOf: metadataFile)
                )
                guard metadataFile.lastPathComponent.lowercased() == "\(metadata.trackID).json",
                      metadata.byteCount > 0 else {
                    throw AudioCacheError.invalidFileName
                }
                let fileURL = try completedFileURL(for: metadata)
                guard fileManager.fileExists(atPath: fileURL.path) else {
                    try fileManager.removeItem(at: metadataFile)
                    continue
                }
                let entry = AudioCacheEntry(fileURL: fileURL, metadata: metadata)
                let hasExpectedSize = leases.values.contains(fileURL)
                    ? true
                    : try fileSize(of: fileURL) == metadata.byteCount
                guard hasExpectedSize else {
                    try removeEntry(entry)
                    print("Audio cache removed an incomplete file for track \(metadata.trackID).")
                    continue
                }
                entries.append(entry)
            } catch {
                try removeFileIfPresent(at: metadataFile)
                print("Audio cache removed invalid metadata \(metadataFile.lastPathComponent): \(error)")
            }
        }

        // Names are unique inside the cache directory; comparing them
        // avoids resolvingSymlinksInPath() (a filesystem walk) for
        // every entry, lease and listed file on every scan.
        let protectedFileNames = Set(
            entries.map { $0.fileURL.lastPathComponent }
                + leases.values.map { $0.lastPathComponent }
        )
        for fileURL in cacheContents where fileURL.pathExtension.lowercased() != "json" {
            let values = try fileURL.resourceValues(forKeys: [.isDirectoryKey])
            guard values.isDirectory != true,
                  !protectedFileNames.contains(fileURL.lastPathComponent) else { continue }
            try fileManager.removeItem(at: fileURL)
            print("Audio cache removed orphaned file \(fileURL.lastPathComponent).")
        }
        return entries
    }

    private func metadataURL(for trackID: Int) -> URL {
        cacheDirectory.appendingPathComponent("\(trackID).json")
    }

    private func completedFileURL(for metadata: AudioCacheMetadata) throws -> URL {
        // "." / ".." pass the lastPathComponent check and point at
        // the cache directory / its parent; "partial" is the
        // partial directory and a .json/.part name aliases
        // metadata/partial files. A size-mismatch cleanup then
        // removeItem'd that directory recursively.
        let ext = (metadata.fileName as NSString).pathExtension.lowercased()
        guard metadata.fileName == URL(fileURLWithPath: metadata.fileName).lastPathComponent,
              !metadata.fileName.isEmpty,
              ![".", "..", "partial"].contains(metadata.fileName),
              ext != "json", ext != "part",
              metadata.byteCount > 0 else {
            throw AudioCacheError.invalidFileName
        }
        return cacheDirectory.appendingPathComponent(metadata.fileName)
    }

    private func sanitizedFileExtension(_ value: String) throws -> String {
        let allowed = CharacterSet.alphanumerics
        // "json"/"part" would make the audio file indistinguishable
        // from metadata/partial files in directory sweeps.
        guard !value.isEmpty,
              value.count <= 10,
              !["json", "part"].contains(value.lowercased()),
              value.unicodeScalars.allSatisfy({ allowed.contains($0) }) else {
            throw AudioCacheError.invalidFileName
        }
        return value.lowercased()
    }

    private func touch(_ fileURL: URL) throws {
        // LRU order only needs hour granularity; a metadata write on
        // every cache hit was pure start-path IO.
        if Date().timeIntervalSince(try modificationDate(of: fileURL)) < 3600 {
            return
        }
        try fileManager.setAttributes([.modificationDate: Date()], ofItemAtPath: fileURL.path)
    }

    private func modificationDate(of fileURL: URL) throws -> Date {
        let values = try fileURL.resourceValues(forKeys: [.contentModificationDateKey])
        return values.contentModificationDate ?? .distantPast
    }

    private func allocatedSize(of fileURL: URL) throws -> Int64 {
        let values = try fileURL.resourceValues(forKeys: [.fileAllocatedSizeKey, .fileSizeKey])
        return Int64(values.fileAllocatedSize ?? values.fileSize ?? 0)
    }

    private func fileSize(of fileURL: URL) throws -> Int64 {
        let values = try fileURL.resourceValues(forKeys: [.fileSizeKey])
        return Int64(values.fileSize ?? 0)
    }

    private func removeEntry(_ entry: AudioCacheEntry) throws {
        try removeFileIfPresent(at: entry.fileURL)
        let metadataURL = metadataURL(for: entry.metadata.trackID)
        if fileManager.fileExists(atPath: metadataURL.path) {
            try fileManager.removeItem(at: metadataURL)
        }
    }

    private func removeCompletedFile(at fileURL: URL) throws {
        try removeFileIfPresent(at: fileURL)
        let metadataFiles = try fileManager.contentsOfDirectory(
            at: cacheDirectory,
            includingPropertiesForKeys: nil
        ).filter { $0.pathExtension.lowercased() == "json" }
        for metadataFile in metadataFiles {
            // One corrupt metadata file must not abort the scan
            // (and the release that triggered it) before the
            // matching entry is found.
            guard let metadata = try? JSONDecoder().decode(
                AudioCacheMetadata.self, from: Data(contentsOf: metadataFile)),
                  let candidate = try? completedFileURL(for: metadata) else { continue }
            if candidate == fileURL {
                try fileManager.removeItem(at: metadataFile)
                return
            }
        }
    }

    private func removePartialFile(at fileURL: URL) throws {
        guard fileManager.fileExists(atPath: fileURL.path) else { return }
        try fileManager.removeItem(at: fileURL)
    }

    private func removeInactivePartialFiles() throws {
        try ensureDirectories()
        let activeNames = activePartialFileNames()
        let partialFiles = try fileManager.contentsOfDirectory(
            at: partialDirectory,
            includingPropertiesForKeys: nil
        )
        for partialFile in partialFiles
        where !activeNames.contains(partialFile.lastPathComponent) {
            try fileManager.removeItem(at: partialFile)
        }
    }

    private func activePartialFileNames() -> Set<String> {
        Set(activeWrites.values.map { $0.partialFileURL.lastPathComponent })
    }

    private func removeFileIfPresent(at fileURL: URL) throws {
        guard fileManager.fileExists(atPath: fileURL.path) else { return }
        try fileManager.removeItem(at: fileURL)
    }
}
