#if os(macOS)
import Foundation
import os

/// Disk cache for full song audio, with LRU eviction by file mtime and
/// in-flight download coalescing. See docs/architecture/automix-spec.md §3.
///
/// Track analyses belong to `AnalysisStore`, which lives outside this cache
/// precisely so that evicting or clearing audio does not throw away the
/// expensive part.
actor EngineAudioCache {
    static let shared = EngineAudioCache()

    struct Key: Hashable, Sendable {
        let trackID: Int
        let level: String          // served quality level, e.g. "exhigh"
        let source: String         // "netease" or "unblock:<source>"
        let fileExtension: String  // "mp3"/"flac"/"m4a", inferred by the caller
    }

    private static let partSuffix = ".part"
    /// Timed lyrics, written by `LyricsSidecar` for the hand-over picker. It
    /// *replaces* the audio extension (the `.lrc` convention
    /// `Audition.Lyrics` reads), so it needs its own path math.
    private static let lyricsExtension = "lrc"

    /// A `.part` touched within this long is a live progressive write and is
    /// left entirely alone by eviction; an older one is an abandoned stream
    /// (skipped mid-song, app quit) that nothing will ever commit.
    static let stalePartAge: TimeInterval = 60 * 60

    private let directory: URL
    private let persistsLimit: Bool
    private var inflight: [Key: (token: UUID, task: Task<URL, Error>)] = [:]
    private(set) var limitBytes: Int64
    /// Resolved paths of files a deck currently has open (or is about to), as
    /// last reported by the player. Lock-protected rather than actor-isolated
    /// so the player can replace it synchronously, in order, from the main
    /// actor — an async hop per change could land out of order.
    private let inUse = OSAllocatedUnfairLock(initialState: Set<String>())

    private init() {
        persistsLimit = true
        directory = CodaDirectories.caches("Audio")
        if UserDefaults.standard.object(forKey: SettingsManager.Keys.audioCacheLimit) != nil {
            limitBytes = max(0, Int64(UserDefaults.standard
                .integer(forKey: SettingsManager.Keys.audioCacheLimit)))
        } else {
            limitBytes = SettingsManager.defaultAudioCacheLimit
        }
    }

    /// A private cache over `directory`, for tests. Does not read or write the
    /// persisted limit.
    init(directory: URL, limitBytes: Int64) {
        persistsLimit = false
        self.directory = directory
        self.limitBytes = limitBytes
    }

    // MARK: - Lookup

    /// Returns the cached file URL on hit and touches its mtime so LRU
    /// eviction treats it as recently used. Returns nil on miss.
    func cachedFileURL(for key: Key) -> URL? {
        let url = fileURL(for: key)
        // A zero-byte entry (an empty 200 body committed before this
        // check existed) is a miss, not a hit: returning it made the
        // track fail forever with no re-download ever attempted.
        let size = (try? url.resourceValues(forKeys: [.fileSizeKey]))?.fileSize ?? 0
        guard size > 0 else { return nil }
        // LRU granularity is hours; a metadata write per lookup is
        // start-path IO for nothing.
        let modified = (try? url.resourceValues(forKeys: [.contentModificationDateKey]))?
            .contentModificationDate ?? .distantPast
        if Date().timeIntervalSince(modified) > 3600 {
            try? FileManager.default.setAttributes([.modificationDate: Date()], ofItemAtPath: url.path)
        }
        return url
    }

    /// Any complete cached file of the track, newest first: offline there is
    /// no network answer to derive a key from.
    func cachedFileURL(trackID: Int) -> URL? {
        let prefix = "\(trackID)-"
        return allFiles()
            .filter {
                $0.size > 0
                    && $0.url.lastPathComponent.hasPrefix(prefix)
                    && !Self.isAuxiliary($0.url)
            }
            .max { $0.modified < $1.modified }?.url
    }

    /// Tracks with a complete cached file, for offline availability.
    func cachedTrackIDs() -> Set<Int> {
        Set(allFiles().compactMap { entry in
            // A zero-byte leftover is not offline availability.
            guard entry.size > 0, !Self.isAuxiliary(entry.url) else { return nil }
            // File names are "<trackID>-<level>-<source>.<ext>"; a
            // negative id's first "-" is its sign, not the separator.
            let name = entry.url.lastPathComponent
            let digits = name.hasPrefix("-")
                ? "-" + String(name.dropFirst().prefix { $0.isNumber })
                : String(name.prefix { $0.isNumber })
            // Require the "<id>-" separator: "123abc.mp3" is not
            // track 123's cache entry.
            guard name.dropFirst(digits.count).first == "-" else { return nil }
            return Int(digits)
        })
    }

    private static func isAuxiliary(_ url: URL) -> Bool {
        url.lastPathComponent.lowercased().hasSuffix(partSuffix)
            || url.pathExtension.lowercased() == lyricsExtension
    }

    /// Stable temporary path for progressive writes of the same key.
    /// Pure path math (directory creation is idempotent), so not isolated.
    nonisolated func partFileURL(for key: Key) -> URL {
        ensureDirectory()
        return URL(fileURLWithPath: fileURL(for: key).path + Self.partSuffix)
    }

    /// Atomically promotes the `.part` file to the final cache entry, then
    /// runs LRU eviction (sparing the file just committed).
    @discardableResult
    func commitPartFile(for key: Key) throws -> URL {
        let part = partFileURL(for: key)
        let final = fileURL(for: key)
        // Verify the part exists before touching the committed file:
        // removing final first and then failing the move destroyed
        // a good cache entry for a stream that never landed.
        guard FileManager.default.fileExists(atPath: part.path) else {
            throw CocoaError(.fileNoSuchFile)
        }
        // A zero-byte part promoted to final is a permanent miss.
        guard ((try? part.resourceValues(forKeys: [.fileSizeKey]))?.fileSize ?? 0) > 0 else {
            try? FileManager.default.removeItem(at: part)
            throw URLError(.zeroByteResource)
        }
        if FileManager.default.fileExists(atPath: final.path) {
            _ = try FileManager.default.replaceItemAt(final, withItemAt: part)
        } else {
            try FileManager.default.moveItem(at: part, to: final)
        }
        evictIfNeeded(sparing: final)
        return final
    }

    // MARK: - Download

    /// Downloads the full file (prefetch path). Concurrent calls for the same
    /// key coalesce into one download. Moves the finished file straight to
    /// its final path — never through the `.part` slot, which belongs to a
    /// possibly concurrent progressive-stream mirror of the same key.
    func download(from remote: URL, key: Key) async throws -> URL {
        if let cached = cachedFileURL(for: key) { return cached }
        if let existing = inflight[key] {
            return try await existing.task.value
        }
        let token = UUID()
        let task = Task<URL, Error> {
            // The task clears its own slot on completion: a caller
            // cancelling its await must not clear it early (that
            // let a second caller start a duplicate download), and
            // a finished task must not linger as a stale hit.
            defer { self.clearInflight(key: key, token: token) }
            let (temp, response) = try await Self.fetch(remote)
            if let http = response as? HTTPURLResponse,
               !(200..<300).contains(http.statusCode) {
                try? FileManager.default.removeItem(at: temp)
                throw URLError(.badServerResponse)
            }
            let byteCount = (try? temp.resourceValues(forKeys: [.fileSizeKey]))?.fileSize ?? 0
            guard byteCount > 0 else {
                try? FileManager.default.removeItem(at: temp)
                throw URLError(.zeroByteResource)
            }
            let final = fileURL(for: key)
            ensureDirectory()
            if FileManager.default.fileExists(atPath: final.path) {
                _ = try FileManager.default.replaceItemAt(final, withItemAt: temp)
            } else {
                try FileManager.default.moveItem(at: temp, to: final)
            }
            evictIfNeeded(sparing: final)
            return final
        }
        inflight[key] = (token, task)
        return try await task.value
    }

    private func clearInflight(key: Key, token: UUID) {
        if inflight[key]?.token == token { inflight[key] = nil }
    }

    /// Downloads `remote`, starting on its CDN twin when its host failed
    /// recently, and retrying once on the twin when the host cannot be
    /// reached (see `NeteaseCDNHost`).
    private static func fetch(_ remote: URL) async throws -> (URL, URLResponse) {
        let first = NeteaseCDNHost.preferred(for: remote)
        // Idle timeout: a stalled CDN otherwise holds the coalesced
        // prefetch (and every caller awaiting it) indefinitely.
        func request(_ url: URL) -> URLRequest {
            var request = URLRequest(url: url)
            request.timeoutInterval = 30
            return request
        }
        do {
            let result = try await URLSession.shared.download(for: request(first))
            NeteaseCDNHost.markReachable(first)
            return result
        } catch {
            guard let twin = NeteaseCDNHost.failover(from: first, after: error) else { throw error }
            do {
                let result = try await URLSession.shared.download(for: request(twin))
                NeteaseCDNHost.markReachable(twin)
                return result
            } catch {
                _ = NeteaseCDNHost.failover(from: twin, after: error)
                throw error
            }
        }
    }

    /// The in-flight coalesced download for this key, if any — lets callers
    /// wait for a prefetch already underway instead of opening a second
    /// transfer of the same file.
    func activeDownload(for key: Key) -> Task<URL, Error>? {
        inflight[key]?.task
    }

    // MARK: - In use

    /// Replace the set of cached files playback has open: both decks' loaded
    /// files, plus the armed next track and the current one's complete file,
    /// which stem pre-renders and seeks re-open by path. Eviction never
    /// deletes these, however stale their mtime — AutoMix candidate prefetches
    /// touch many files, so LRU order alone does not keep a playing file safe.
    nonisolated func setFilesInUse(_ urls: some Sequence<URL>) {
        let paths = Set(urls.map(Self.identity))
        inUse.withLock { $0 = paths }
    }

    /// One spelling per file (`/var` vs `/private/var`, `..`), so a URL the
    /// player built and one read back from the directory compare equal.
    private static func identity(_ url: URL) -> String {
        url.standardizedFileURL.resolvingSymlinksInPath().path
    }

    // MARK: - Limits & maintenance

    /// 0 means unlimited. Shrinking the limit evicts immediately.
    func setLimitBytes(_ bytes: Int64) {
        limitBytes = max(0, bytes)
        // A private (test) cache must not overwrite the real limit.
        if persistsLimit {
            UserDefaults.standard.set(limitBytes, forKey: SettingsManager.Keys.audioCacheLimit)
        }
        evictIfNeeded(sparing: nil)
    }

    func totalUsageBytes() -> Int64 {
        allFiles().reduce(0) { $0 + $1.size }
    }

    func removeAll() {
        try? FileManager.default.removeItem(at: directory)
        ensureDirectory()
    }

    // MARK: - Paths

    private nonisolated func fileURL(for key: Key) -> URL {
        directory.appendingPathComponent(fileName(for: key))
    }

    private nonisolated func fileName(for key: Key) -> String {
        "\(key.trackID)-\(Self.sanitize(key.level))-\(Self.sanitize(key.source)).\(Self.sanitize(key.fileExtension))"
    }

    /// Keeps file-name components free of path separators and other
    /// filesystem-hostile characters.
    private static func sanitize(_ component: String) -> String {
        // Injective escaping: "_" itself and every hostile scalar
        // become _<hex>, so "unblock:qq" and "unblock_qq" no
        // longer collide on one filename (wrong audio served).
        var result = ""
        for scalar in component.unicodeScalars {
            if CharacterSet.alphanumerics.contains(scalar)
                || scalar == "." || scalar == "-" {
                result.append(Character(scalar))
            } else {
                // Fixed width, or "_1"+"a" would collide with U+001A.
                result += String(format: "_%06x", scalar.value)
            }
        }
        return result.isEmpty ? "_" : result
    }

    private nonisolated func ensureDirectory() {
        try? FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
    }

    // MARK: - LRU eviction

    private struct Entry {
        let url: URL
        let size: Int64
        let modified: Date
    }

    private func allFiles() -> [Entry] {
        let keys: [URLResourceKey] = [.fileSizeKey, .contentModificationDateKey]
        guard let urls = try? FileManager.default.contentsOfDirectory(
            at: directory, includingPropertiesForKeys: keys) else { return [] }
        return urls.compactMap { url in
            // Directories are not cache entries: counting one at size
            // 0 and evicting it recursively deleted whatever lived
            // under it while freeing nothing on the books.
            guard let values = try? url.resourceValues(forKeys: Set(keys).union([.isDirectoryKey])),
                  values.isDirectory != true else { return nil }
            return Entry(url: url,
                         size: Int64(values.fileSize ?? 0),
                         modified: values.contentModificationDate ?? .distantPast)
        }
    }

    /// Deletes least-recently-used audio (and its `.lrc`) until usage fits
    /// the limit. Never removed: `spare`, files registered through
    /// ``setFilesInUse(_:)``, and live `.part` files.
    ///
    /// The `.part` rule, and why: a live one (touched within
    /// ``stalePartAge``) is being written by the playing stream and cannot be
    /// deleted, so it is not counted either — counting what may not be
    /// evicted only made every pass strip the whole cache chasing a total it
    /// could never reach. It is counted once it commits. A stale one is an
    /// abandoned stream nothing will ever commit, so it counts and is
    /// evictable like any other file, by age.
    func evictIfNeeded(sparing spare: URL?) {
        guard limitBytes > 0 else { return }
        let staleBefore = Date().addingTimeInterval(-Self.stalePartAge)
        let files = allFiles().filter {
            !($0.url.lastPathComponent.hasSuffix(Self.partSuffix) && $0.modified >= staleBefore)
        }
        var usage = files.reduce(0) { $0 + $1.size }
        guard usage > limitBytes else { return }

        var protected = inUse.withLock { $0 }
        if let spare { protected.insert(Self.identity(spare)) }
        let lyricsSizes = Dictionary(
            uniqueKeysWithValues: files
                .filter { $0.url.pathExtension == Self.lyricsExtension }
                .map { ($0.url.path, $0.size) })
        let candidates = files
            .filter {
                // A `.lrc` is not audio; evicting it on its own would strip
                // a live track of its hand-over words to reclaim a few KB.
                $0.url.pathExtension != Self.lyricsExtension
                    && !protected.contains(Self.identity($0.url))
            }
            .sorted { $0.modified < $1.modified }

        for entry in candidates {
            guard usage > limitBytes else { break }
            // Only count bytes actually freed: subtracting on a
            // failed removal stopped the pass over the limit with
            // the file still on disk.
            guard (try? FileManager.default.removeItem(at: entry.url)) != nil else { continue }
            usage -= entry.size
            // The lyrics follow the audio out; a file left behind would
            // otherwise outlive every track that ever passed through.
            let lyricsPath = entry.url.deletingPathExtension()
                .appendingPathExtension(Self.lyricsExtension).path
            if let lyricsSize = lyricsSizes[lyricsPath],
               (try? FileManager.default.removeItem(atPath: lyricsPath)) != nil {
                usage -= lyricsSize
            }
        }
    }
}
#endif
