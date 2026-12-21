import CryptoKit
import Foundation
import ImageIO

/// Small track and artwork data stays separate from audio bytes.
actor OfflineMetadataStore {
    static let shared = OfflineMetadataStore(directory: OfflineStore.shared.directory.appendingPathComponent("metadata"))
    nonisolated let directory: URL
    private var lastCleanup = Date.distantPast
    /// Artwork fetches in flight, by scope + URL. The actor is
    /// reentrant across the download await, so playback, prefetch
    /// and download setup for the same song each used to fetch the
    /// same cover concurrently.
    private var artworkFetches: Set<String> = []

    init(directory: URL) { self.directory = directory }

    static func key(_ value: String) -> String {
        SHA256.hash(data: Data(value.utf8)).map { String(format: "%02x", $0) }.joined()
    }

    private func folder(_ scope: String) -> URL { directory.appendingPathComponent(Self.key(scope), isDirectory: true) }

    func save(track: Track, scope: String) throws {
        try write(JSONEncoder().encode(track), to: folder(scope).appendingPathComponent("track-\(track.id).json"))
    }

    func track(id: Int, scope: String) -> Track? {
        guard let data = boundedData(
            at: folder(scope).appendingPathComponent("track-\(id).json"),
            limit: 4 * 1024 * 1024) else { return nil }
        return try? JSONDecoder().decode(Track.self, from: data)
    }

    /// Metadata files are small; a corrupt/planted huge file must
    /// not be read whole into memory on the playback path.
    private func boundedData(at url: URL, limit: Int) -> Data? {
        guard let size = (try? url.resourceValues(forKeys: [.fileSizeKey]))?.fileSize,
              size <= limit else { return nil }
        return try? Data(contentsOf: url)
    }

    func saveArtwork(_ data: Data, url: URL, scope: String) throws {
        // Validate from header properties only: creating the full
        // image to check validity decoded an original-size cover
        // just to throw it away. Display decode is bounded in
        // ImageCache.
        guard data.count <= 12 * 1024 * 1024,
              let source = CGImageSourceCreateWithData(data as CFData, nil),
              let properties = CGImageSourceCopyPropertiesAtIndex(source, 0, nil) as? [CFString: Any],
              let width = properties[kCGImagePropertyPixelWidth] as? Int,
              width > 0, width <= 8_192,
              let height = properties[kCGImagePropertyPixelHeight] as? Int,
              height > 0, height <= 8_192 else {
            throw OfflineAudioError.invalidResource
        }
        try write(data, to: artworkURL(url, scope: scope))
    }

    func artwork(url: URL, scope: String) -> Data? {
        boundedData(at: artworkURL(url, scope: scope), limit: 12 * 1024 * 1024)
    }

    /// Lyrics kept beside a cached/downloaded song so it shows
    /// words offline like a download. `requestedSource` is the
    /// listener's per-track choice the response answers; an
    /// automatic response may serve any later automatic load,
    /// a manual source's response only that source.
    struct StoredLyrics: Codable {
        let requestedSource: LyricsSource
        let resolvedSource: LyricsSource
        let response: LyricResponse

        /// Whether these stored words may answer a load asking for
        /// `source`. An exact requested-source match always may.
        /// Stored automatic words may also answer a manual request
        /// as an offline fallback (the UI still reports
        /// `resolvedSource`, so nothing is mislabelled), and stored
        /// manual words may answer an automatic request: automatic
        /// means "best available", and offline these are the only
        /// words there are. A different manual source may not
        /// silently substitute for the one the listener picked
        /// while a network answer is still possible -- callers use
        /// this only where the alternative is no lyrics at all.
        func canServeOffline(_ source: LyricsSource) -> Bool {
            requestedSource == source
                || requestedSource == .automatic
                || source == .automatic
        }
    }

    func saveLyrics(_ stored: StoredLyrics, trackID: Int, scope: String) throws {
        try write(JSONEncoder().encode(stored),
                  to: folder(scope).appendingPathComponent("lyrics-\(trackID).json"))
    }

    /// Background-prefetch variant: writes only when the stored
    /// words are still the ones the prefetch saw when it started
    /// (`expected` is their requested source, nil for none). A
    /// manual source switch that saved meanwhile wins; the slow
    /// background resolve must not overwrite it. The check and the
    /// write are one actor turn, so no save can slip between them.
    func saveLyricsIfUnchanged(_ stored: StoredLyrics, trackID: Int, scope: String,
                               replacingRequestedSource expected: LyricsSource?) throws {
        guard lyrics(trackID: trackID, scope: scope)?.requestedSource == expected else { return }
        try saveLyrics(stored, trackID: trackID, scope: scope)
    }

    func lyrics(trackID: Int, scope: String) -> StoredLyrics? {
        guard let data = boundedData(
            at: folder(scope).appendingPathComponent("lyrics-\(trackID).json"),
            limit: 4 * 1024 * 1024)
        else { return nil }
        return try? JSONDecoder().decode(StoredLyrics.self, from: data)
    }

    func hasDisplayData(track: Track, scope: String) -> Bool {
        let hasArtwork = track.album.picUrl.flatMap(URL.init(string:)).map { artwork(url: $0, scope: scope) != nil } ?? true
        return hasArtwork
    }

    func fetchDisplayData(track: Track, scope: String) async {
        guard !Task.isCancelled else { return }
        do { try save(track: track, scope: scope) } catch { return }
        // Already holding the cover: refetching on every network
        // change (metadataPending jobs are retried there) burned
        // a round trip per flap for bytes already on disk.
        if let url = track.album.picUrl.flatMap(URL.init(string:)),
           artwork(url: url, scope: scope) != nil { return }
        guard let key = artworkFetchKey(track: track, scope: scope),
              artworkFetches.insert(key).inserted else { return }
        defer { artworkFetches.remove(key) }
        if let (url, data) = await fetchArtwork(track: track) {
            try? saveArtwork(data, url: url, scope: scope)
        }
    }

    private func artworkFetchKey(track: Track, scope: String) -> String? {
        track.album.picUrl.map { "\(scope)\u{1}\($0)" }
    }

    /// What a song the cache holds needs to show offline like a download: its
    /// record and artwork. Artwork is fetched once.
    func keepPlaybackData(track: Track, scope: String) async {
        try? save(track: track, scope: scope)
        await fetchArtworkIfNeeded(track: track, scope: scope)
    }

    /// The record lands now; the artwork fetch (a network round
    /// trip) runs behind it. The queue prefetcher awaited the
    /// fetch between window downloads, so a slow cover delayed
    /// the next song's transfer by its whole round trip.
    func keepPlaybackDataInBackground(track: Track, scope: String) {
        try? save(track: track, scope: scope)
        Task { await fetchArtworkIfNeeded(track: track, scope: scope) }
    }

    private func fetchArtworkIfNeeded(track: Track, scope: String) async {
        guard let url = track.album.picUrl.flatMap(URL.init(string:)), artwork(url: url, scope: scope) == nil,
              let key = artworkFetchKey(track: track, scope: scope),
              artworkFetches.insert(key).inserted else { return }
        defer { artworkFetches.remove(key) }
        if let (url, data) = await fetchArtwork(track: track), !Task.isCancelled {
            try? saveArtwork(data, url: url, scope: scope)
        }
    }

    /// Keep display data for audio, pending downloads and the current queue.
    /// Recent writes get a short grace period for in-flight playback/download setup.
    func pruneUnused(audio: OfflineStore, protectedTracks: [String: Set<Int>], force: Bool = false) async throws {
        let now = Date()
        guard force || now.timeIntervalSince(lastCleanup) >= 300 else { return }
        let previousCleanup = lastCleanup
        lastCleanup = now
        do {
            var kept = try await audio.metadataTrackIDs()
            for (scope, ids) in protectedTracks { kept[scope, default: []].formUnion(ids) }
            var filesToKeep: [String: Set<String>] = [:]
            for (scope, ids) in kept {
                let key = Self.key(scope)
                for id in ids {
                    filesToKeep[key, default: []].formUnion(["track-\(id).json", "lyrics-\(id).json"])
                    if let cover = track(id: id, scope: scope)?.album.picUrl.flatMap(URL.init(string:)) {
                        filesToKeep[key, default: []].insert(artworkURL(cover, scope: scope).lastPathComponent)
                    }
                }
            }
            guard FileManager.default.fileExists(atPath: directory.path) else { return }
            let folders = try FileManager.default.contentsOfDirectory(at: directory, includingPropertiesForKeys: [.isDirectoryKey])
            for folder in folders where (try? folder.resourceValues(forKeys: [.isDirectoryKey]).isDirectory) == true {
                let protected = filesToKeep[folder.lastPathComponent] ?? []
                for file in try FileManager.default.contentsOfDirectory(at: folder, includingPropertiesForKeys: [.contentModificationDateKey]) {
                    let name = file.lastPathComponent
                    guard !protected.contains(name), ["track-", "lyrics-", "art-"].contains(where: name.hasPrefix),
                          let modified = try file.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate,
                          modified < now.addingTimeInterval(-60) else { continue }
                    try FileManager.default.removeItem(at: file)
                }
                if try FileManager.default.contentsOfDirectory(atPath: folder.path).isEmpty { try FileManager.default.removeItem(at: folder) }
            }
        } catch {
            lastCleanup = previousCleanup
            throw error
        }
    }

    private func fetchArtwork(track: Track) async -> (URL, Data)? {
        guard let original = track.album.picUrl.flatMap(URL.init(string:)),
              let url = track.album.picUrl?.resizedImageURL(640) else { return nil }
        // Capped while streaming: `URLSession.data` landed the
        // whole body (a signed original can be tens of megabytes)
        // before saveArtwork's 12 MB check ever ran.
        let outcome = await CappedImageDownload.fetch(
            URLRequest(url: url.imageSourceURL),
            configuration: .default, limit: 12 * 1024 * 1024)
        guard case .success(let data, let response) = outcome,
              let http = response as? HTTPURLResponse,
              (200..<300).contains(http.statusCode) else { return nil }
        return (original, data)
    }

    private func artworkURL(_ url: URL, scope: String) -> URL {
        var components = URLComponents(url: url.imageSourceURL, resolvingAgainstBaseURL: false)
        let queryItems = components?.queryItems?.filter { $0.name != "param" }
        components?.queryItems = queryItems
        if components?.queryItems?.isEmpty == true { components?.queryItems = nil }
        // http/https and thumbnail sizes refer to the same artwork.
        components?.scheme = "https"
        // Copy out before assigning back: reading `components` on the
        // right while mutating it on the left is an overlapping
        // access and does not compile.
        let host = components?.host?.lowercased()
        components?.host = host
        components?.fragment = nil
        if components?.port == 80 || components?.port == 443 {
            components?.port = nil
        }
        let sortedQueryItems = components?.queryItems?.sorted {
            ($0.name, $0.value ?? "") < ($1.name, $1.value ?? "")
        }
        components?.queryItems = sortedQueryItems
        return folder(scope).appendingPathComponent("art-\(Self.key(components?.string ?? url.absoluteString))")
    }

    private func write(_ data: Data, to url: URL) throws {
        try FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        try data.write(to: url, options: .atomic)
        var directory = directory
        var values = URLResourceValues()
        values.isExcludedFromBackup = true
        try directory.setResourceValues(values)
        #if os(iOS)
        try FileManager.default.setAttributes([.protectionKey: FileProtectionType.completeUntilFirstUserAuthentication], ofItemAtPath: url.path)
        #endif
    }
}
