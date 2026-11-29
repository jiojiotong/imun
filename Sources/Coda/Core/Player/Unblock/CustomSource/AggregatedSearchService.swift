import Combine
import Foundation

/// One search hit from a custom source, normalized across scripts.
///
/// The hit keeps the platform song ID the script's `musicUrl` needs, so
/// playback never goes back to an official lookup: `platformSongID` is the
/// script's `meta.<platform>.id` when it has one (Migu only puts the real
/// ID there; its top-level `id` is a synthetic placeholder), else the
/// top-level `id`.
struct SourcedTrack: Sendable, Hashable, Codable {
    let title: String
    let artist: String
    let album: String
    let durationMS: Int
    /// LX platform code: wy/tx/kg/kw/mg/qs.
    let platform: String
    /// The platform song ID the script's `musicUrl` needs.
    let platformSongID: String
    /// The source script that returned it; merged with "、" on dedup.
    let sourceName: String
    let pictureURL: URL?
    /// Raw per-platform IDs from the script's `meta` object.
    let meta: [String: String]

    init(title: String, artist: String, album: String, durationMS: Int, platform: String,
         platformSongID: String, sourceName: String, pictureURL: URL?, meta: [String: String]) {
        self.title = title
        self.artist = artist
        self.album = album
        self.durationMS = durationMS
        self.platform = platform
        self.platformSongID = platformSongID
        self.sourceName = sourceName
        self.pictureURL = pictureURL
        self.meta = meta
    }

    init(result: LXSearchResult, sourceName: String) {
        title = result.name
        artist = result.singer
        album = result.albumName
        durationMS = Self.durationMS(from: result.interval)
        platform = result.source
        let metaID = result.meta["\(result.source).id"].flatMap { $0.isEmpty ? nil : $0 }
        platformSongID = metaID ?? result.id
        self.sourceName = sourceName
        pictureURL = result.picture.flatMap(URL.init(string:))
        meta = result.meta
    }

    /// "mm:ss" → milliseconds; 0 when the script gives no usable duration.
    static func durationMS(from interval: String) -> Int {
        let parts = interval.split(separator: ":").compactMap { Int($0) }
        guard parts.count == 2 else { return 0 }
        return (parts[0] * 60 + parts[1]) * 1000
    }

    /// Stable, launch-independent ID for the catalog: FNV-1a over
    /// "platform:id", kept positive (Swift's `Hasher` is randomized per
    /// launch and would break persisted catalog entries).
    static func stableID(platform: String, id: String) -> Int {
        var hash: UInt64 = 0xcbf29ce484222325
        for byte in "\(platform):\(id)".utf8 {
            hash ^= UInt64(byte)
            hash &*= 0x100000001b3
        }
        let value = Int(bitPattern: UInt(hash & 0x7fffffffffffffff))
        return value == 0 ? 1 : value
    }

    /// The app's track model for this hit. The LX platform is carried in
    /// `lxPlatform`/`lxPlatformID` on the song; the display provider is the
    /// closest app provider (Kuwo results ride on Bodian, whose catalog is
    /// Kuwo's; Migu has no provider and rides on NetEase as a neutral
    /// carrier — neither is used for audio, which always resolves through
    /// the custom sources).
    func providerSong() -> ProviderSong {
        let source: ProviderSongSource
        var qqMid: String?
        var kugouHash: String?
        var bodian: BodianTrackReference?
        var qishui: QishuiTrackReference?
        switch platform {
        case "wy": source = .netease
        case "tx": source = .qq; qqMid = platformSongID
        case "kg": source = .kugou; kugouHash = platformSongID
        case "kw": source = .bodian; bodian = .init(musicID: platformSongID)
        case "qs": source = .qishui; qishui = .init(trackID: platformSongID)
        default: source = .netease
        }
        return ProviderSong(id: Self.stableID(platform: platform, id: platformSongID),
                            name: title, artists: artist, album: album, coverURL: pictureURL,
                            duration: TimeInterval(durationMS) / 1000, source: source,
                            qqMid: qqMid, kugouHash: kugouHash, qishui: qishui, bodian: bodian,
                            lxPlatform: platform, lxPlatformID: platformSongID)
    }
}

enum AggregatedSearchError: LocalizedError {
    case timedOut

    var errorDescription: String? {
        switch self {
        case .timedOut: return String(localized: "音源搜索超时")
        }
    }
}

/// Searches every enabled custom source that declares search, in parallel,
/// and merges the hits. Sources that only declare `musicUrl` (e.g. 长青)
/// are skipped here — they cannot find songs, they can only swap the
/// address of a song another source found, which happens at playback time
/// in `CustomUnblockSource`.
enum AggregatedSearchService {
    static let perPlatformTimeout: TimeInterval = 12
    static let searchLimit = 20

    /// Searches all searchable platforms of all enabled sources for one
    /// keyword. A source that fails or times out contributes nothing; an
    /// empty result is not an error.
    static func search(keyword: String, limit: Int = searchLimit) async -> [SourcedTrack] {
        let keyword = keyword.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !keyword.isEmpty else { return [] }
        let sources = await CustomSourceStore.shared.enabledSources
        let found = await withTaskGroup(of: [SourcedTrack].self) { group in
            for source in sources {
                group.addTask { await Self.search(source: source, keyword: keyword) }
            }
            var all: [SourcedTrack] = []
            for await partial in group { all += partial }
            return all
        }
        return Array(dedupe(found, keyword: keyword).prefix(limit))
    }

    /// Searches several keywords at once, in parallel, and merges the hits.
    /// The fan-out lives here — not in the @MainActor mode player — so the
    /// keyword tasks run on the cooperative pool instead of serializing on
    /// the main actor. Callers dedupe and order the merged hits themselves.
    /// Hits come back in keyword order, not completion order, so the merged
    /// queue is deterministic from one tap to the next.
    static func search(keywords: [String], limit: Int = searchLimit) async -> [SourcedTrack] {
        let keywords = keywords.map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }.filter { !$0.isEmpty }
        guard !keywords.isEmpty else { return [] }
        return await withTaskGroup(of: (Int, [SourcedTrack]).self) { group in
            for (index, keyword) in keywords.enumerated() {
                group.addTask { (index, await Self.search(keyword: keyword, limit: limit)) }
            }
            var byIndex: [(Int, [SourcedTrack])] = []
            for await partial in group { byIndex.append(partial) }
            return byIndex.sorted { $0.0 < $1.0 }.flatMap { $0.1 }
        }
    }

    private static func search(source: CustomSource, keyword: String) async -> [SourcedTrack] {
        let runtime: LXScriptRuntime
        do {
            (runtime, _) = try await CustomSourceStore.shared.runtime(for: source.id)
        } catch {
            return []
        }
        // 汽水 (qs) hits are unplayable and dropped before they can enter
        // the merge: the only upstream that serves qs addresses
        // (qishuiH5GetUrl) is rejected by the server's version check
        // (status 1000062, no audio), and no other source declares qs, so
        // a qs hit can never resolve to a stream. Filtering here — before
        // dedupe — also keeps a qs copy from shadowing a playable kw/wy/mg
        // copy of the same song.
        let platforms = runtime.searchablePlatforms.sorted().filter { $0 != "qs" }
        guard !platforms.isEmpty else { return [] }
        return await withTaskGroup(of: [SourcedTrack].self) { group in
            for platform in platforms {
                group.addTask {
                    do {
                        let results = try await Self.withTimeout(Self.perPlatformTimeout) {
                            try await runtime.search(platform: platform, keyword: keyword)
                        }
                        return results.map { SourcedTrack(result: $0, sourceName: source.name) }
                    } catch {
                        return []
                    }
                }
            }
            var all: [SourcedTrack] = []
            for await partial in group { all += partial }
            return all
        }
    }

    /// Same title + same artist (normalized) is one song, even when two
    /// sources return it: keep the first, merge the source names. Exact
    /// title matches come first; the rest keep their arrival order.
    static func dedupe(_ tracks: [SourcedTrack], keyword: String) -> [SourcedTrack] {
        var merged: [String: SourcedTrack] = [:]
        var order: [String] = []
        for track in tracks {
            let key = "\(normalized(track.title))‖\(normalized(track.artist))"
            if let existing = merged[key] {
                if !existing.sourceName.contains(track.sourceName) {
                    merged[key] = SourcedTrack(title: existing.title, artist: existing.artist,
                                               album: existing.album, durationMS: existing.durationMS,
                                               platform: existing.platform,
                                               platformSongID: existing.platformSongID,
                                               sourceName: existing.sourceName + "、" + track.sourceName,
                                               pictureURL: existing.pictureURL, meta: existing.meta)
                }
            } else {
                merged[key] = track
                order.append(key)
            }
        }
        let keywordNorm = normalized(keyword)
        return order.compactMap { merged[$0] }.enumerated()
            .sorted { (score($0.element, keyword: keywordNorm), $0.offset)
                < (score($1.element, keyword: keywordNorm), $1.offset) }
            .map(\.element)
    }

    private static func score(_ track: SourcedTrack, keyword: String) -> Int {
        let title = normalized(track.title)
        if title == keyword { return 0 }
        if title.hasPrefix(keyword) { return 1 }
        return 2
    }

    static func normalized(_ text: String) -> String {
        text.lowercased()
            .components(separatedBy: .punctuationCharacters).joined()
            .components(separatedBy: .whitespaces).joined()
    }

    /// Builds playable tracks from search hits, registering them in the
    /// catalog like any other search result. Falls back to a direct build
    /// when registration throws. MainActor because the catalog is.
    @MainActor
    static func tracks(for sourced: [SourcedTrack]) -> [Track] {
        let songs = sourced.map { $0.providerSong() }
        if let registered = try? PlatformMusicAPI.shared.tracks(songs) { return registered }
        return songs.map { song in
            Track(id: song.id, song: song,
                  artists: [ArtistRef(id: 0, name: song.artists)],
                  album: AlbumRef(id: 0, name: song.album, picUrl: song.coverURL?.absoluteString))
        }
    }

    private static func withTimeout<T: Sendable>(
        _ seconds: TimeInterval, _ operation: @escaping @Sendable () async throws -> T
    ) async throws -> T {
        try await withThrowingTaskGroup(of: T.self) { group in
            group.addTask { try await operation() }
            group.addTask {
                try await Task.sleep(nanoseconds: UInt64(seconds * 1_000_000_000))
                throw AggregatedSearchError.timedOut
            }
            defer { group.cancelAll() }
            guard let result = try await group.next() else { throw AggregatedSearchError.timedOut }
            return result
        }
    }
}

/// The last good queue per mode, persisted so a mode still plays when the
/// search backend comes back empty (it flaps: whole minutes return 0 hits
/// for every keyword). A fresh non-empty queue replaces the cache; an empty
/// search never overwrites it. No expiry: a stale queue beats silence, and
/// every tap tries the live search first anyway.
enum ModeQueueCache {
    private static func key(for modeID: String) -> String { "imun.modeQueueCache.\(modeID)" }

    static func save(_ tracks: [SourcedTrack], modeID: String) {
        guard let data = try? JSONEncoder().encode(Array(tracks.prefix(30))) else { return }
        UserDefaults.standard.set(data, forKey: key(for: modeID))
    }

    static func load(modeID: String) -> [SourcedTrack]? {
        guard let data = UserDefaults.standard.data(forKey: key(for: modeID)),
              let tracks = try? JSONDecoder().decode([SourcedTrack].self, from: data) else { return nil }
        return tracks
    }
}

/// Plays a listening mode: searches its keywords through the custom
/// sources, builds a queue, and hands it to the player. Owns the tile
/// state (pending while searching, selected while its queue is current)
/// so the home grid does not need to know about search at all.
@MainActor
final class ImunModePlayer: ObservableObject {
    @Published private(set) var pendingModeID: String?
    @Published private(set) var playingModeID: String?
    /// Set when the user taps a mode with no custom source enabled: the home
    /// page shows an alert pointing at Settings → 自定义音源 → 推荐音源.
    /// (A tap with sources enabled but no hits keeps the old
    /// "此场景暂无推荐歌曲" toast.)
    @Published var showsNoSourceAlert = false

    private var modeTrackIDs: Set<Int> = []
    private var playTask: Task<Void, Never>?
    private var cancellables = Set<AnyCancellable>()

    init() {
        PlayerService.shared.$currentTrack
            .sink { [weak self] track in
                // The Combine closure is not MainActor-isolated; hop back
                // before touching the published selection state.
                Task { @MainActor [weak self] in
                    guard let self else { return }
                    if let track, modeTrackIDs.contains(track.id) { return }
                    playingModeID = nil
                    // A track outside the mode queue means the user started
                    // something else while a mode search was still running:
                    // stop that search, or it would finish and steal the
                    // song just tapped. Safe: the mode's own start sets
                    // modeTrackIDs synchronously right after
                    // playSourcedTracks, with no suspension between, so the
                    // hop back to the main actor can never land in between
                    // and cancel the mode's own playback.
                    if pendingModeID != nil {
                        playTask?.cancel()
                        pendingModeID = nil
                    }
                }
            }
            .store(in: &cancellables)
    }

    func play(_ mode: ImunMode) {
        playTask?.cancel()
        // No enabled source means no search can run: say so instead of
        // searching and reporting "此场景暂无推荐歌曲". The check reads the
        // stored list, so it works before any script has loaded.
        guard CustomSourceStore.shared.hasEnabledSources else {
            pendingModeID = nil
            playingModeID = nil
            showsNoSourceAlert = true
            return
        }
        pendingModeID = mode.id
        playingModeID = nil
        playTask = Task { [weak self] in
            guard let self else { return }
            defer { if pendingModeID == mode.id { pendingModeID = nil } }
            do {
                let sourced = try await self.sourcedTracks(for: mode)
                try Task.checkCancellation()
                // The search backend flaps: when it comes back empty, play
                // the mode's last good queue instead of showing nothing.
                // A fresh non-empty queue replaces the cache; an empty one
                // never overwrites it.
                let tracks: [Track]
                if sourced.isEmpty {
                    guard let cached = ModeQueueCache.load(modeID: mode.id), !cached.isEmpty else {
                        ToastCenter.shared.show(String(localized: "此场景暂无推荐歌曲"))
                        return
                    }
                    tracks = AggregatedSearchService.tracks(for: cached)
                    ToastCenter.shared.show(String(localized: "这次没搜到歌，播上次的"))
                } else {
                    ModeQueueCache.save(sourced, modeID: mode.id)
                    tracks = AggregatedSearchService.tracks(for: sourced)
                }
                ImunListeningHistory.record(artists: tracks.compactMap { $0.artists.first?.name })
                PlayerService.shared.playSourcedTracks(tracks)
                modeTrackIDs = Set(tracks.map(\.id))
                playingModeID = mode.id
            } catch is CancellationError {
                return
            } catch {
                ToastCenter.shared.show(error.localizedDescription)
            }
        }
    }

    /// Searches the mode's keywords and returns the hits as `SourcedTrack`s
    /// (not yet registered in the catalog): the caller decides whether they
    /// are played as-is, or the cached queue should stand in.
    private func sourcedTracks(for mode: ImunMode) async throws -> [SourcedTrack] {
        let keywords = mode.keywordsForPlayback()
        try Task.checkCancellation()
        // Keywords run in parallel: the old serial loop paid one full search
        // round per keyword (~11s for three). There is no mid-way stop any
        // more — the merged hits are deduped and cut to 30 below, as before.
        let found = await AggregatedSearchService.search(keywords: keywords, limit: 10)
        try Task.checkCancellation()
        let deduped = AggregatedSearchService.dedupe(found, keyword: keywords.first ?? "")
        let ordered = mode.sort == .shuffled ? deduped.shuffled() : deduped
        return Array(ordered.prefix(30))
    }
}
