// Adapted from WXRIW/Lyricify-Lyrics-Helper (Apache-2.0).
// Swift port of QQMusic/LRCLIB/Kugou providers and KRC decoding; see ThirdPartyNotices.
import Foundation
import zlib

enum LyricsSource: String, CaseIterable, Identifiable, Codable {
    case automatic, netease, qqMusic, kugou, qishui, bodian, lrclib
    static let providers: [Self] = [.netease, .qqMusic, .kugou, .qishui, .bodian, .lrclib]
    var id: String { rawValue }
    var title: String {
        switch self {
        case .automatic: return "自动优选"
        case .netease: return "网易云音乐"
        case .qqMusic: return "QQ 音乐"
        case .kugou: return "酷狗音乐"
        case .qishui: return "汽水音乐"
        case .bodian: return "波点音乐"
        case .lrclib: return "LRCLIB"
        }
    }
    /// Manual per-track source choices, keyed by the track's full
    /// identity (platform + platform id, or metadata) — never the
    /// bare numeric `Track.id`, which collides across platforms
    /// (a QQ song and a NetEase song routinely share an id, and
    /// each inherited the other's manual source). Stored as an
    /// ordered list so the oldest choices can be evicted: the old
    /// dictionary grew without bound and was rewritten whole on
    /// every pick.
    static let maximumRememberedTrackSources = 500
    private static let storageKey = "lyrics.trackSources.v2"
    private static let legacyStorageKey = "lyrics.trackSources"

    private static func rememberedEntries(_ defaults: UserDefaults) -> [(key: String, source: Self)] {
        let rows = defaults.stringArray(forKey: storageKey) ?? []
        // Cap on read too: a hand-edited or pre-cap blob must not
        // make every track change scan an unbounded list.
        return rows.suffix(maximumRememberedTrackSources).compactMap { row in
            let parts = row.split(separator: "\t", maxSplits: 1)
            guard parts.count == 2, let source = Self(rawValue: String(parts[1])),
                  source != .automatic else { return nil }
            return (String(parts[0]), source)
        }
    }

    static func saved(for track: Track, defaults: UserDefaults = .standard) -> Self {
        let key = AlternativeLyricsAPI.trackIdentity(for: track)
        if let remembered = rememberedEntries(defaults).last(where: { $0.key == key }) {
            return remembered.source
        }
        // Legacy bare-id entries are only unambiguous for a plain
        // NetEase track (no platform handle); a platform track
        // must not inherit whatever song shared its numeric id.
        if track.platformSong == nil, track.id > 0,
           let legacy = defaults.dictionary(forKey: legacyStorageKey) as? [String: String],
           let source = legacy[String(track.id)].flatMap(Self.init(rawValue:)),
           source != .automatic {
            return source
        }
        return .automatic
    }

    func save(for track: Track, defaults: UserDefaults = .standard) {
        let key = AlternativeLyricsAPI.trackIdentity(for: track)
        var entries = Self.rememberedEntries(defaults).filter { $0.key != key }
        if self != .automatic { entries.append((key, self)) }
        if entries.count > Self.maximumRememberedTrackSources {
            entries.removeFirst(entries.count - Self.maximumRememberedTrackSources)
        }
        defaults.set(entries.map { "\($0.key)\t\($0.source.rawValue)" },
                     forKey: Self.storageKey)
        // Retire this track's legacy bare-id entry (now migrated
        // to the identity key) and prune invalid legacy values so
        // the old dictionary cannot grow or resurrect a choice
        // the user just replaced with automatic.
        if var legacy = defaults.dictionary(forKey: Self.legacyStorageKey) as? [String: String] {
            var changed = false
            if track.platformSong == nil, legacy.removeValue(forKey: String(track.id)) != nil {
                changed = true
            }
            let valid = legacy.filter {
                Self(rawValue: $0.value) != nil && $0.value != Self.automatic.rawValue
            }
            if valid.count != legacy.count { legacy = valid; changed = true }
            if changed {
                if legacy.isEmpty { defaults.removeObject(forKey: Self.legacyStorageKey) }
                else { defaults.set(legacy, forKey: Self.legacyStorageKey) }
            }
        }
    }
}

extension LyricsSource {
    /// The toast for a failed lyrics load. A source with no lyrics for the
    /// song is only worth saying when the user picked that source; automatic
    /// loads on every track change stay quiet about it.
    func failureToast(for error: Error, userInitiated: Bool, keptLyrics: Bool) -> String? {
        guard (error as? AlternativeLyricsAPI.Failure) == .noMatch else {
            return String(localized: "\(title)：\(error.localizedDescription)")
        }
        guard userInitiated else { return nil }
        if self == .automatic { return String(localized: "未找到这首歌的同步歌词") }
        return keptLyrics
            ? String(localized: "\(title)没有这首歌的歌词，已保留当前歌词")
            : String(localized: "\(title)没有这首歌的歌词，可尝试其他来源")
    }
}

enum AlternativeLyricsAPI {
    enum Failure: LocalizedError, Equatable {
        case noMatch, invalidResponse
        var errorDescription: String? {
            switch self {
            case .noMatch: return "此来源没有找到匹配的同步歌词，请尝试其他来源。"
            case .invalidResponse: return "歌词来源暂时不可用，请稍后重试或切换来源。"
            }
        }
    }

    static func resolve(track: Track, source: LyricsSource,
                        onUpdate: (@Sendable (LyricsSelection) async -> Void)? = nil) async throws -> LyricsSelection {
        try Task.checkCancellation()
        // Positive and negative (no-match) answers are cached for
        // 15 minutes per track+source, manual sources included:
        // replaying a song or re-picking a source must not refetch
        // six providers, and a song with no lyrics must not be
        // re-searched on every play. Transient errors are not
        // cached, so a network blip never poisons the next retry.
        switch await LyricsResolveCache.shared.value(for: track, source: source) {
        case .hit(let selection): return selection
        case .miss: throw Failure.noMatch
        case .none: break
        }
        do {
            let selection: LyricsSelection
            if source == .automatic {
                selection = try await automatic(track: track, onUpdate: onUpdate) { source in
                    try await candidates(track: track, source: source)
                }
            } else {
                let results = try await candidates(track: track, source: source)
                try Task.checkCancellation()
                guard let best = LyricsMatching.best(results, for: track) else {
                    throw Failure.noMatch
                }
                selection = best
            }
            try Task.checkCancellation()
            await LyricsResolveCache.shared.store(selection, for: track, source: source)
            return selection
        } catch Failure.noMatch {
            await LyricsResolveCache.shared.storeMiss(for: track, source: source)
            throw Failure.noMatch
        }
    }

    /// Stable cache identity for a track. The old cache keyed on the
    /// whole `Track` value, so the same song arriving with a
    /// different cover URL or credit spelling missed every time.
    /// Platform handles win; metadata is the fallback.
    static func cacheKey(for track: Track, source: LyricsSource) -> String {
        "\(source.rawValue)|\(trackIdentity(for: track))"
    }

    /// Stable identity for a track, shared by the resolve cache
    /// and the remembered manual source. Platform handles win;
    /// metadata is the fallback.
    static func trackIdentity(for track: Track) -> String {
        if let song = track.platformSong,
           let platform = song.lxPlatform, let id = song.lxPlatformID, !id.isEmpty {
            return "lx:\(platform):\(id)"
        } else if let song = track.platformSong {
            return song.identityKey
        } else if track.id > 0 {
            return "netease-\(track.id)"
        } else {
            let title = LyricsMatching.normalized(track.name)
            let artists = track.artists.map { LyricsMatching.normalized($0.name) }
                .filter { !$0.isEmpty }.sorted().joined(separator: ",")
            // Album belongs in the identity: the same title,
            // artist and near-identical duration on a different
            // album is a different recording (studio vs live vs
            // re-record), and sharing a cache/manual-source entry
            // served the other recording's lyrics.
            let album = LyricsMatching.normalized(track.album.name)
            return "meta:\(title)|\(artists)|\(album)|\(Int(track.duration / 2))"
        }
    }

    /// Each provider runs independently with a deadline. Arrival order does not
    /// affect ranking, and a missing or broken provider cannot discard good hits.
    static func automatic(track: Track, timeout: TimeInterval = 12,
                          onUpdate: (@Sendable (LyricsSelection) async -> Void)? = nil,
                          loader: @escaping @Sendable (LyricsSource) async throws -> [LyricsCandidate]) async throws -> LyricsSelection {
        // A provider outcome is either candidates (possibly none:
        // a definitive no-match from that source) or a transient
        // failure (network error, invalid response, deadline).
        // Collapsing failures into [] made a network blip look
        // like "no lyrics anywhere", and resolve() then negative-
        // cached that verdict for 15 minutes.
        enum Outcome: Sendable {
            case candidates([LyricsCandidate])
            case transientFailure
        }
        let (results, sawTransientFailure) = await withTaskGroup(
            of: Outcome.self, returning: ([LyricsCandidate], Bool).self) { group in
            for source in LyricsSource.providers {
                group.addTask {
                    await withTaskGroup(of: Outcome.self) { race in
                        race.addTask {
                            do { return .candidates(try await loader(source)) }
                            catch Failure.noMatch { return .candidates([]) }
                            catch { return .transientFailure }
                        }
                        race.addTask {
                            try? await Task.sleep(nanoseconds: UInt64(max(0, timeout) * 1_000_000_000))
                            return .transientFailure
                        }
                        let first = await race.next() ?? .transientFailure
                        race.cancelAll()
                        return first
                    }
                }
            }
            var all: [LyricsCandidate] = []
            var transient = false
            var previousIdentity: String?
            for await outcome in group {
                switch outcome {
                case .candidates(let candidates):
                    all.append(contentsOf: candidates)
                case .transientFailure:
                    transient = true
                }
                if !Task.isCancelled, let best = LyricsMatching.best(all, for: track),
                   best.updateIdentity != previousIdentity {
                    previousIdentity = best.updateIdentity
                    await onUpdate?(best)
                }
            }
            return (all, transient)
        }
        try Task.checkCancellation()
        if let selection = LyricsMatching.best(results, for: track) {
            return selection
        }
        // No selection and at least one source never really
        // answered: that is "temporarily unavailable", not a
        // no-match, so resolve() must not negative-cache it.
        if sawTransientFailure { throw Failure.invalidResponse }
        throw Failure.noMatch
    }

    private static func candidates(track: Track, source: LyricsSource) async throws -> [LyricsCandidate] {
        try Task.checkCancellation()
        switch source {
        case .automatic: return []
        case .netease:
            // A QQ, Kugou or Qishui track's id is a local handle, not a
            // Netease id. But an imun track carries its exact Netease id
            // in lxPlatformID (lxPlatform "wy") — the old platformSong
            // guard rejected those too, so the exact source never ran
            // for imun songs and only fuzzy search sources remained.
            let neteaseID: Int?
            if let song = track.platformSong {
                if song.lxPlatform == "wy" {
                    neteaseID = song.lxPlatformID.flatMap(Int.init)
                } else if song.lxPlatform == nil, song.source == .netease {
                    neteaseID = song.id
                } else {
                    neteaseID = nil
                }
            } else {
                neteaseID = track.id
            }
            guard let neteaseID, neteaseID > 0 else { return [] }
            let response = try await NeteaseAPI.lyric(id: neteaseID)
            return [LyricsCandidate(source: .netease, id: String(neteaseID), title: track.name,
                artists: track.artists.map(\.name), album: track.album.name, duration: track.duration,
                response: response, matchedByID: true)]
        case .qqMusic: return try await qqMusic(track)
        case .kugou: return try await kugou(track)
        case .qishui: return try await qishui(track)
        case .bodian: return try await bodian(track)
        case .lrclib: return try await lrclib(track)
        }
    }

    /// Top candidate lyric fetches concurrently, order preserved.
    /// Providers used to fetch their top 3 serially, stacking three
    /// RTTs (each request allows 18s) before that provider's best
    /// candidate could compete; automatic mode already races
    /// providers, this removes the serial tail inside each one.
    private static func concurrentCandidates<Item: Sendable>(
        _ items: [Item],
        fetch: @escaping @Sendable (Item) async -> LyricsCandidate?
    ) async -> [LyricsCandidate] {
        await withTaskGroup(of: (Int, LyricsCandidate?).self) { group in
            for (index, item) in items.enumerated() {
                group.addTask { (index, await fetch(item)) }
            }
            var slots: [Int: LyricsCandidate] = [:]
            for await (index, candidate) in group {
                if let candidate { slots[index] = candidate }
            }
            return items.indices.compactMap { slots[$0] }
        }
    }

    private static func qishui(_ track: Track) async throws -> [LyricsCandidate] {
        let api = await QishuiMusicAPI.shared
        // An imun Qishui track has no qishui reference; its exact track
        // id rides in lxPlatformID (lxPlatform "qs"). Without this the
        // exact source fell through to search, which needs a Qishui
        // session the imun client does not have.
        let exactID = track.platformSong?.qishui?.trackID
            ?? (track.platformSong?.lxPlatform == "qs" ? track.platformSong?.lxPlatformID : nil)
        if let id = exactID, !id.isEmpty {
            do {
                let response = try await api.lyric(trackID: id)
                return [LyricsCandidate(source: .qishui, id: id, title: track.name,
                    artists: track.artists.map(\.name), album: track.album.name, duration: track.duration,
                    response: response, matchedByID: true)]
            } catch { try Task.checkCancellation() }
            // Exact fetch failed; searching remains possible, like QQ.
        }

        let keyword = ([track.name] + track.artists.prefix(1).map(\.name)).joined(separator: " ")
        let page = try await api.search(keyword: keyword, playlists: false, limit: 15, offset: 0)
        let matches = await rankedHits(page.songs.filter { $0.qishui?.trackID.isEmpty == false }, track: track) {
            ($0.name, [$0.artists], $0.album, $0.duration)
        }
        let results = await concurrentCandidates(Array(matches.prefix(3))) { song in
            guard let id = song.qishui?.trackID,
                  let response = try? await api.lyric(trackID: id) else { return nil }
            return LyricsCandidate(source: .qishui, id: id, title: song.name,
                artists: [song.artists], album: song.album, duration: song.duration, response: response)
        }
        try Task.checkCancellation()
        return results
    }

    /// Bodian serves Kuwo's word-timed lyrics to anyone; a Bodian track
    /// names its own recording, others are matched by search.
    private static func bodian(_ track: Track) async throws -> [LyricsCandidate] {
        let api = await BodianMusicAPI.lyricsClient
        if let id = track.platformSong?.bodian?.musicID {
            let response = try await api.lyric(musicID: id)
            return [LyricsCandidate(source: .bodian, id: id, title: track.name,
                artists: track.artists.map(\.name), album: track.album.name, duration: track.duration,
                response: response, matchedByID: true)]
        }
        let keyword = ([track.name] + track.artists.prefix(1).map(\.name)).joined(separator: " ")
        let songs = try await api.searchSongs(keyword: keyword, limit: 15, offset: 0).songs
        let matches = await rankedHits(songs.filter { $0.bodian != nil }, track: track) {
            ($0.name, $0.bodian?.artists?.map(\.name) ?? [$0.artists], $0.album, $0.duration)
        }
        let results = await concurrentCandidates(Array(matches.prefix(3))) { song in
            guard let id = song.bodian?.musicID, let response = try? await api.lyric(musicID: id),
                  response.nolyric != true else { return nil }
            return makeCandidate(source: .bodian, id: id, title: song.name,
                artists: song.bodian?.artists?.map(\.name) ?? [song.artists], album: song.album,
                duration: song.duration, response: response, track: track)
        }
        try Task.checkCancellation()
        return results
    }

    private static func request(_ base: String, query: [String: String] = [:], body: [String: Any]? = nil,
                                referer: String? = nil) async throws -> [String: Any] {
        var components = URLComponents(string: base)!
        if !query.isEmpty { components.queryItems = query.sorted { $0.key < $1.key }.map { URLQueryItem(name: $0.key, value: $0.value) } }
        var request = URLRequest(url: components.url!, timeoutInterval: 18)
        // Third-party requests never share the music account's cookies.
        request.httpShouldHandleCookies = false
        request.setValue("Coda/1.0", forHTTPHeaderField: "User-Agent")
        request.setValue(referer, forHTTPHeaderField: "Referer")
        if let body {
            request.httpMethod = "POST"
            request.httpBody = try JSONSerialization.data(withJSONObject: body)
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        let (data, response) = try await URLSession.shared.data(for: request)
        try Task.checkCancellation()
        guard let http = response as? HTTPURLResponse else { throw Failure.invalidResponse }
        if http.statusCode == 404 { throw Failure.noMatch }
        guard (200..<300).contains(http.statusCode) else { throw Failure.invalidResponse }
        let json = try JSONSerialization.jsonObject(with: data)
        if let object = json as? [String: Any] { return object }
        if let list = json as? [[String: Any]] { return ["results": list] }
        throw Failure.invalidResponse
    }

    static func response(lrc: String, translation: String? = nil, yrc: String? = nil) throws -> LyricResponse {
        guard !LyricsParser.parseLRC(lrc).isEmpty else { throw Failure.noMatch }
        return LyricResponse(lrc: .init(lyric: lrc), tlyric: translation.map { .init(lyric: $0) },
                             romalrc: nil, yrc: yrc.map { .init(lyric: $0) }, ytlrc: nil, yromalrc: nil,
                             lyricUser: nil, transUser: nil, nolyric: nil, uncollected: nil)
    }

    /// The shared instrumental marker, for platforms that flag instrumentals
    /// outside the lyric text (Kugou's language, Qishui's vocal, LRCLIB's
    /// instrumental) or in their own wording (QQ Music).
    static func instrumentalResponse() -> LyricResponse {
        var response = LyricResponse(lrc: .init(lyric: "[00:00.00]纯音乐，请欣赏"), tlyric: nil, romalrc: nil, yrc: nil,
                                     ytlrc: nil, yromalrc: nil, lyricUser: nil, transUser: nil, nolyric: nil, uncollected: nil)
        response.pureMusic = true
        return response
    }

    /// Ranks search hits by metadata. When some hit names the song but none
    /// is accepted, the track's catalog aliases are loaded once (cached per
    /// artist) and the hits ranked again: "李闰珉" may be "Yiruma".
    static func rankedHits<Hit>(_ hits: [Hit], track: Track,
                                metadata: (Hit) -> (title: String, artists: [String], album: String?, duration: Double?)) async -> [Hit] {
        func ranked() -> [Hit] {
            hits.compactMap { hit -> (Hit, Double)? in
                let item = metadata(hit)
                return LyricsMatching.metadataScore(title: item.title, artists: item.artists, album: item.album,
                                                    duration: item.duration, track: track).map { (hit, $0) }
            }.sorted { $0.1 > $1.1 }.map(\.0)
        }
        let first = ranked()
        guard first.isEmpty, hits.contains(where: { LyricsMatching.titleMatch(metadata($0).title, track: track) != nil }) else {
            return first
        }
        await LyricsArtistAliases.shared.load(for: track)
        return ranked()
    }

    static func matchScore(title: String, artist: String, duration: Double, track: Track) -> Double? {
        guard LyricsMatching.metadataScore(title: title, artists: [artist], album: nil, duration: duration,
                                          track: track, instrumental: false) != nil else { return nil }
        return abs(duration - track.duration)
    }

    private static func makeCandidate(source: LyricsSource, id: String, title: String, artists: [String],
                                      album: String?, duration: Double?, response: LyricResponse, track: Track,
                                      matchedByID: Bool = false) -> LyricsCandidate? {
        let candidate = LyricsCandidate(source: source, id: id, title: title, artists: artists,
                                        album: album, duration: duration, response: response, matchedByID: matchedByID)
        return LyricsMatching.score(candidate, for: track) == nil ? nil : candidate
    }

    private static func lrclib(_ track: Track) async throws -> [LyricsCandidate] {
        // Search exposes album and duration for every recording. The exact get
        // endpoint can hide a better album match behind its single result.
        let search = try await request("https://lrclib.net/api/search", query: ["track_name": track.name,
            "artist_name": track.artists.first?.name ?? track.artistNames])
        return (search["results"] as? [[String: Any]] ?? []).compactMap { item in
            let instrumental = item["instrumental"] as? Bool == true
            guard let response = instrumental ? instrumentalResponse()
                    : try? response(lrc: item["syncedLyrics"] as? String ?? "") else { return nil }
            return makeCandidate(source: .lrclib, id: String(describing: item["id"] ?? ""),
                title: item["trackName"] as? String ?? "", artists: [item["artistName"] as? String ?? ""],
                album: item["albumName"] as? String, duration: (item["duration"] as? NSNumber)?.doubleValue,
                response: response, track: track)
        }
    }

    private static func qqMusic(_ track: Track) async throws -> [LyricsCandidate] {
        // A QQ Music track names its own recording; no search can do better.
        // If that fetch fails, searching remains possible.
        if let song = track.platformSong, song.source == .qq, let mid = song.qqMid, !mid.isEmpty {
            do {
                let response = try await qqLyrics(songID: song.id > 0 ? song.id : nil, mid: mid)
                return [LyricsCandidate(source: .qqMusic, id: mid, title: track.name, artists: track.artists.map(\.name),
                    album: track.album.name, duration: track.duration, response: response, matchedByID: true)]
            } catch { try Task.checkCancellation() }
        }
        let body: [String: Any] = ["req_1": ["method": "DoSearchForQQMusicDesktop", "module": "music.search.SearchCgiService",
            "param": ["num_per_page": 20, "page_num": 1, "query": "\(track.name) \(track.artistNames)", "search_type": 0]]]
        let json = try await request("https://u6.y.qq.com/cgi-bin/musicu.fcg", body: body, referer: "https://c.y.qq.com/")
        let req = json["req_1"] as? [String: Any]
        let data = req?["data"] as? [String: Any]
        let bodyData = data?["body"] as? [String: Any]
        let songs = ((bodyData?["song"] as? [String: Any])?["list"] as? [[String: Any]] ?? []).filter { $0["mid"] is String }
        func artists(_ song: [String: Any]) -> [String] {
            (song["singer"] as? [[String: Any]] ?? []).compactMap { $0["name"] as? String }
        }
        func album(_ song: [String: Any]) -> String? { (song["album"] as? [String: Any])?["name"] as? String }
        let matches = await rankedHits(songs, track: track) {
            ($0["title"] as? String ?? "", artists($0), album($0), ($0["interval"] as? NSNumber)?.doubleValue)
        }
        struct Hit: Sendable {
            let mid: String
            let songID: Int?
            let title: String
            let artists: [String]
            let album: String?
            let duration: Double?
        }
        let hits = matches.prefix(3).map { song in
            Hit(mid: song["mid"] as! String,
                songID: (song["id"] as? NSNumber)?.intValue,
                title: song["title"] as? String ?? "",
                artists: artists(song), album: album(song),
                duration: (song["interval"] as? NSNumber)?.doubleValue)
        }
        let results = await concurrentCandidates(hits) { hit in
            guard let response = try? await qqLyrics(songID: hit.songID, mid: hit.mid) else { return nil }
            return makeCandidate(source: .qqMusic, id: hit.mid, title: hit.title,
                artists: hit.artists, album: hit.album, duration: hit.duration,
                response: response, track: track)
        }
        try Task.checkCancellation()
        return results
    }

    private static func qqLyrics(songID: Int?, mid: String) async throws -> LyricResponse {
        if let songID {
            for requestsQRC in [true, false] {
                do {
                    let payload = try await qqPlayLyricInfo(songID: songID, mid: mid, requestsQRC: requestsQRC)
                    let response = try qqLyricsResponse(payload, base64Encoded: true)
                    guard response.yrc != nil else { return response }
                    // QQ's line timeline may differ from its QRC timeline.
                    // Preserve both so the shared parser can align translations.
                    var fallbackLRC: String?
                    do {
                        let fallback = try await qqPlayLyricInfo(songID: songID, mid: mid, requestsQRC: false)
                        fallbackLRC = try qqLyricsResponse(fallback, base64Encoded: true).lrc?.lyric
                    } catch { try Task.checkCancellation() }
                    return try qqLyricsResponse(payload, base64Encoded: true, fallbackLRC: fallbackLRC)
                } catch { try Task.checkCancellation() }
            }
        }
        let json = try await request("https://c.y.qq.com/lyric/fcgi-bin/fcg_query_lyric_new.fcg",
            query: ["songmid": mid, "format": "json", "nobase64": "1", "g_tk": "5381", "platform": "yqq"],
            referer: "https://c.y.qq.com/")
        return try qqLyricsResponse(json, base64Encoded: false)
    }

    private static func qqPlayLyricInfo(songID: Int, mid: String, requestsQRC: Bool) async throws -> [String: Any] {
        // Request QRC first, following MeloX's QQ Music client profile.
        let body: [String: Any] = ["comm": ["ct": 11, "cv": "1003006", "uin": 0, "tmeAppID": "qqmusiclight"],
            "req_0": ["module": "music.musichallSong.PlayLyricInfo", "method": "GetPlayLyricInfo",
                      "param": ["songID": songID, "songMID": mid, "crypt": 1, "ct": 19, "cv": 2111,
                                "trans": 1, "roma": 0, "qrc": requestsQRC ? 1 : 0,
                                "qrc_t": 0, "lrc_t": 0, "trans_t": 0, "type": 0]]]
        let data = try JSONSerialization.data(withJSONObject: body)
        let json = try await request("https://u.y.qq.com/cgi-bin/musicu.fcg",
            query: ["data": String(decoding: data, as: UTF8.self)], referer: "https://y.qq.com/")
        guard (json["code"] as? Int) == 0,
              let result = json["req_0"] as? [String: Any], (result["code"] as? Int) == 0,
              let lyrics = result["data"] as? [String: Any] else { throw Failure.invalidResponse }
        return lyrics
    }

    static func qqLyricsResponse(_ json: [String: Any], base64Encoded: Bool,
                                 fallbackLRC: String? = nil) throws -> LyricResponse {
        guard let original = json["lyric"] as? String else { throw Failure.invalidResponse }
        func decoded(_ text: String) -> String? {
            if !base64Encoded { return decodeEntities(text) }
            // QRC remains encrypted hex even when the response says crypt=0.
            if let decoded = QQMusicLyricDecoder.decode(text) { return decoded }
            guard let data = Data(base64Encoded: text), let value = String(data: data, encoding: .utf8) else { return nil }
            return decodeEntities(value)
        }
        guard let lrc = decoded(original) else { throw Failure.invalidResponse }
        // QQ Music marks instrumentals with its own sentence, at "[00:00:00]".
        if isQQInstrumental(lrc) { return instrumentalResponse() }
        let translation = (json["trans"] as? String).flatMap(decoded).map { text in
            text.components(separatedBy: .newlines).filter { line in
                line.replacingOccurrences(of: #"\[[^\]]*\]"#, with: "", options: .regularExpression)
                    .trimmingCharacters(in: .whitespacesAndNewlines) != "//"
            }.joined(separator: "\n")
        }
        let yrc = QRCLyricNormalizer.normalize(lrc)
        if !yrc.isEmpty {
            let lines = LyricsParser.parseYRC(yrc)
            guard lines.contains(where: { $0.words?.isEmpty == false }) else { throw Failure.invalidResponse }
            let generatedLRC = lines.map { line in
                let milliseconds = Int((line.time * 1000).rounded())
                return String(format: "[%02d:%02d.%03d]%@", milliseconds / 60000,
                              milliseconds / 1000 % 60, milliseconds % 1000, line.text)
            }.joined(separator: "\n")
            return try response(lrc: fallbackLRC ?? generatedLRC, translation: translation, yrc: yrc)
        }
        return try response(lrc: lrc, translation: translation)
    }

    private static func decodeEntities(_ text: String) -> String {
        var value = text
        for (entity, replacement) in [("&#39;", "'"), ("&apos;", "'"), ("&quot;", "\""), ("&lt;", "<"), ("&gt;", ">"), ("&amp;", "&")] {
            value = value.replacingOccurrences(of: entity, with: replacement)
        }
        return value
    }

    static func isQQInstrumental(_ lyric: String) -> Bool {
        let lines = lyric.components(separatedBy: .newlines).filter { !$0.trimmingCharacters(in: .whitespaces).isEmpty }
        return lines.count <= 10 && lines.contains { $0.contains("没有填词的纯音乐") || $0.contains("纯音乐，请欣赏") }
    }

    private static func kugou(_ track: Track) async throws -> [LyricsCandidate] {
        // A Kugou track's hash names its recording; those hits need no metadata
        // match (they are often titled without the "(Live)" the track carries).
        var hashed: [[String: Any]] = []
        if let hash = track.platformSong?.kugouHash, !hash.isEmpty {
            let json = try? await request("https://lyrics.kugou.com/search", query: ["ver": "1", "man": "yes", "client": "pc",
                "hash": hash, "duration": String(track.durationMS)])
            hashed = json?["candidates"] as? [[String: Any]] ?? []
        }
        var matches = hashed.map { ($0, true) }
        if matches.isEmpty {
            let json = try await request("https://lyrics.kugou.com/search", query: ["ver": "1", "man": "yes", "client": "pc",
                "keyword": LyricsTitle.searchKeyword(for: track), "duration": String(track.durationMS)])
            // This endpoint has no album field; leave it unknown in the shared score.
            matches = await rankedHits(json["candidates"] as? [[String: Any]] ?? [], track: track) {
                ($0["song"] as? String ?? "", [$0["singer"] as? String ?? ""], nil,
                 ((($0["duration"] as? NSNumber)?.doubleValue).map { $0 / 1000 }))
            }.map { ($0, false) }
        }
        struct Hit: Sendable {
            let id: String
            let key: String
            let title: String
            let artists: [String]
            let duration: Double?
            let instrumental: Bool
            let byHash: Bool
        }
        let hits: [Hit] = matches.prefix(3).compactMap { item, byHash in
            guard let id = item["id"] as? String,
                  let key = item["accesskey"] as? String else { return nil }
            return Hit(
                id: id, key: key,
                title: byHash ? track.name : item["song"] as? String ?? "",
                artists: byHash ? track.artists.map(\.name) : [item["singer"] as? String ?? ""],
                duration: ((item["duration"] as? NSNumber)?.doubleValue).map { $0 / 1000 },
                instrumental: item["language"] as? String == "纯音乐",
                byHash: byHash)
        }
        let results = await concurrentCandidates(hits) { hit in
            do {
                // Kugou flags instrumentals on the candidate; their lyric files
                // are often user uploads of unrelated prose, so never read them.
                let response: LyricResponse
                if hit.instrumental {
                    response = instrumentalResponse()
                } else {
                    let download = try await request("https://lyrics.kugou.com/download", query: ["ver": "1", "client": "pc", "id": hit.id,
                        "accesskey": hit.key, "fmt": "krc", "charset": "utf8"])
                    guard let content = download["content"] as? String else { return nil }
                    response = try decodeKRC(content)
                }
                return makeCandidate(source: .kugou, id: hit.id, title: hit.title, artists: hit.artists, album: nil,
                    duration: hit.duration, response: response, track: track, matchedByID: hit.byHash)
            } catch {
                return nil
            }
        }
        try Task.checkCancellation()
        return results
    }

    static func decodeKRC(_ content: String) throws -> LyricResponse {
        // A KRC payload is a few tens of KB. Cap both sides so a
        // hostile or broken response cannot make us allocate
        // unboundedly, and grow the output buffer instead of
        // zeroing a fixed 4 MiB for every song (which also
        // rejected any lyric that legitimately decompressed
        // past 4 MiB).
        let maximumCompressedBytes = 2 * 1024 * 1024
        let maximumDecompressedBytes = 16 * 1024 * 1024
        guard content.count <= maximumCompressedBytes * 2,
              let data = Data(base64Encoded: content),
              data.count <= maximumCompressedBytes + 4,
              data.starts(with: [0x6b, 0x72, 0x63, 0x31]) else { throw Failure.invalidResponse }
        let key: [UInt8] = [0x40, 0x47, 0x61, 0x77, 0x5e, 0x32, 0x74, 0x47, 0x51, 0x36, 0x31, 0x2d, 0xce, 0xd2, 0x6e, 0x69]
        let compressed = data.dropFirst(4).enumerated().map { $0.element ^ key[$0.offset % key.count] }
        guard !compressed.isEmpty else { throw Failure.invalidResponse }
        var capacity = min(max(compressed.count * 4, 64 * 1024), maximumDecompressedBytes)
        while true {
            var output = [UInt8](repeating: 0, count: capacity)
            var size = uLongf(output.count)
            let status = compressed.withUnsafeBufferPointer { input in
                output.withUnsafeMutableBufferPointer { out in
                    uncompress(out.baseAddress!, &size, input.baseAddress!, uLong(compressed.count))
                }
            }
            if status == Z_OK {
                guard let text = String(bytes: output.prefix(Int(size)), encoding: .utf8) else {
                    throw Failure.invalidResponse
                }
                return try parseKRC(text)
            }
            guard status == Z_BUF_ERROR, capacity < maximumDecompressedBytes else {
                throw Failure.invalidResponse
            }
            capacity = min(capacity * 2, maximumDecompressedBytes)
        }
    }

    static func parseKRC(_ text: String) throws -> LyricResponse {
        let translations = krcTranslations(text)
        var lrc: [String] = [], yrc: [String] = [], translatedLRC: [String] = []
        // KRC translations align by timed-line index, including
        // empty timed lines (instrumental breaks carry a
        // "[start,duration]" line with no word tags and still
        // consume a translation row). Counting only emitted
        // lines shifted every later translation one line early.
        var lineIndex = 0
        for raw in text.components(separatedBy: .newlines) {
            let line = raw.trimmingCharacters(in: .whitespacesAndNewlines).replacingOccurrences(of: "\u{feff}", with: "")
            guard let head = line.firstMatch(of: #/^\[(\d+),(\d+)\]/#), let start = Int(head.output.1) else { continue }
            let translationIndex = lineIndex
            lineIndex += 1
            let words = line.matches(of: #/<(\d+),(\d+),\d+>(.*?)(?=<\d+,\d+,\d+>|$)/#)
            guard !words.isEmpty else { continue }
            let plain = words.map { String($0.output.3) }.joined()
            let timestamp = String(format: "[%02d:%02d.%03d]", start / 60000, start / 1000 % 60, start % 1000)
            if translationIndex < translations.count,
               let translation = translations[translationIndex], !translation.isEmpty, translation != "//" {
                translatedLRC.append(timestamp + translation)
            }
            lrc.append(timestamp + plain)
            let timed = words.compactMap { word -> String? in
                guard let offset = Int(word.output.1), offset <= Int.max - start else { return nil }
                return "(\(start + offset),\(word.output.2),0)\(word.output.3)"
            }
            guard timed.count == words.count else { continue }
            yrc.append("[\(start),\(head.output.2)]\(timed.joined())")
        }
        return try response(lrc: lrc.joined(separator: "\n"),
                            translation: translatedLRC.isEmpty ? nil : translatedLRC.joined(separator: "\n"),
                            yrc: yrc.joined(separator: "\n"))
    }

    private static func krcTranslations(_ text: String) -> [String?] {
        guard let tag = text.range(of: "[language:"),
              let end = text[tag.upperBound...].firstIndex(of: "]"),
              let data = Data(base64Encoded: String(text[tag.upperBound..<end])),
              let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let content = json["content"] as? [[String: Any]],
              // Type 0 contains pronunciation; type 1 contains translations.
              let translation = content.first(where: { ($0["type"] as? Int) == 1 }),
              let rows = translation["lyricContent"] as? [Any] else { return [] }
        return rows.map { row in
            ((row as? [Any])?.first as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
        }
    }
}

/// 15-minute positive/negative cache for lyrics resolves, keyed by
/// the stable identity above (per source, automatic included).
actor LyricsResolveCache {
    static let shared = LyricsResolveCache()
    enum Entry {
        case hit(LyricsSelection)
        case miss
        case none
    }
    private var entries: [String: (date: Date, selection: LyricsSelection?)] = [:]
    private let ttl: TimeInterval = 900

    func value(for track: Track, source: LyricsSource) -> Entry {
        let key = AlternativeLyricsAPI.cacheKey(for: track, source: source)
        guard let entry = entries[key], Date().timeIntervalSince(entry.date) < ttl else {
            entries[key] = nil
            return .none
        }
        return entry.selection.map(Entry.hit) ?? .miss
    }

    func store(_ selection: LyricsSelection, for track: Track, source: LyricsSource) {
        put(selection, for: track, source: source)
    }

    func storeMiss(for track: Track, source: LyricsSource) {
        put(nil, for: track, source: source)
    }

    private func put(_ selection: LyricsSelection?, for track: Track, source: LyricsSource) {
        let now = Date()
        entries = entries.filter { now.timeIntervalSince($0.value.date) < ttl }
        if entries.count >= 80,
           let oldest = entries.min(by: { $0.value.date < $1.value.date })?.key {
            entries[oldest] = nil
        }
        entries[AlternativeLyricsAPI.cacheKey(for: track, source: source)] = (now, selection)
    }
}
