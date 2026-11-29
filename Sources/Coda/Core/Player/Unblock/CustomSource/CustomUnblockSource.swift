import Foundation

/// The user's imported custom sources, as one unblock source. Each enabled
/// script is tried in list order; within a script, the track's own platform
/// goes first (with its own song ID), then NetEase, QQ Music and KuGou, whose
/// song IDs imun can find by search.
struct CustomUnblockSource: UnblockSource {
    let id = AudioSourceID.custom

    /// Platforms imun can supply a song ID for, in fallback order.
    static let searchablePlatforms = ["wy", "tx", "kg"]
    /// LX quality tokens from lowest to highest.
    static let tokenOrder = ["128k", "320k", "flac", "flac24bit"]
    /// Streams below this are previews or placeholders, not the track.
    static let minimumBitrate: Double = 96_000

    func isAvailable() async -> Bool {
        await CustomSourceStore.shared.hasEnabledSources
    }

    func isSignedIn() async -> Bool { false }

    func resolve(_ query: UnblockQuery, quality: AudioQuality) async throws -> UnblockStream? {
        let ids = await CustomSourceStore.shared.enabledSources.map(\.id)
        var lastError: Error?
        for sourceID in ids {
            try Task.checkCancellation()
            let runtime: LXScriptRuntime
            let capabilities: LXScriptRuntime.Capabilities
            do {
                (runtime, capabilities) = try await CustomSourceStore.shared.runtime(for: sourceID)
            } catch {
                lastError = error
                continue
            }
            for platform in Self.platforms(for: query, declared: capabilities) {
                try Task.checkCancellation()
                guard let info = Self.musicInfo(platform: platform, query: query) else { continue }
                // A tier is a per-track lottery: a dead 320k link must not
                // hide a live 128k link for the same song on the same
                // platform, so step down one tier at a time before moving
                // on to the next platform.
                for token in Self.tokens(for: quality, declared: capabilities[platform] ?? []) {
                    try Task.checkCancellation()
                    do {
                        let address = try await runtime.musicURL(platform: platform, quality: token, musicInfo: info)
                        if let stream = await Self.stream(address, durationMS: query.durationMS) { return stream }
                    } catch is CancellationError {
                        throw CancellationError()
                    } catch {
                        lastError = error
                    }
                }
            }
        }
        // An error means "try again later"; only a clean miss is remembered.
        if let lastError { throw lastError }
        return nil
    }

    func qualityOptions(_ query: UnblockQuery) async throws -> [AudioQualityOption] {
        var options: [AudioQualityOption] = []
        for tier: AudioQuality in [.standard, .exhigh, .lossless, .hires] {
            guard let stream = try? await resolve(query, quality: tier), let served = stream.quality,
                  !options.contains(where: { $0.quality == served }) else { continue }
            options.append(.init(quality: served, title: stream.title ?? AudioQualityOption.unifiedTitle(quality: served)))
        }
        return options
    }

    // MARK: - Platforms and tiers

    static func platforms(for query: UnblockQuery, declared: LXScriptRuntime.Capabilities) -> [String] {
        let own: String? = switch query.origin {
        case .netease: "wy"
        case .qq: "tx"
        case .kugou: "kg"
        case .qishui: "qs"
        case .bodian: "kw"
        }
        // The platform the track was found on goes first, then its own
        // platform, then the official-search platforms, then the remaining
        // LX-only platforms — all filtered to what the script declares.
        var order: [String] = []
        if let lx = query.lxPlatform { order.append(lx) }
        if let own { order.append(own) }
        order += searchablePlatforms.filter { $0 != own && $0 != query.lxPlatform }
        order += ["kw", "mg", "qs"].filter { !order.contains($0) }
        var seen = Set<String>()
        return order.filter { declared[$0] != nil && seen.insert($0).inserted }
    }

    /// The highest declared token not above the wanted tier; the lowest when
    /// all are above it; the wanted token when the script lists none.
    static func token(for quality: AudioQuality, declared: [String]) -> String {
        let wanted: String
        switch quality {
        case .standard: wanted = "128k"
        case .higher, .exhigh: wanted = "320k"
        case .lossless: wanted = "flac"
        case .hires, .jyeffect, .sky, .jymaster: wanted = "flac24bit"
        }
        let known = tokenOrder.filter(declared.contains)
        guard !known.isEmpty, let limit = tokenOrder.firstIndex(of: wanted) else { return wanted }
        return known.last { tokenOrder.firstIndex(of: $0)! <= limit } ?? known[0]
    }

    /// Quality tokens to try for one platform, highest first: the token
    /// for the wanted tier, then one step down at a time to 128k.
    /// `token(for:)` itself is unchanged.
    static func tokens(for quality: AudioQuality, declared: [String]) -> [String] {
        let first = token(for: quality, declared: declared)
        guard let top = tokenOrder.firstIndex(of: first) else { return [first] }
        let below = tokenOrder[0...top].reversed().filter(declared.contains)
        return below.isEmpty ? [first] : below
    }

    // MARK: - Song IDs

    /// The platform song ID the track already carries, if any. `neteaseID`
    /// is deliberately NOT used for NetEase: it is the catalog identifier,
    /// not the NetEase song ID, and the official lookup that used to resolve
    /// it is gone (imun has no platform accounts).
    static func carriedID(for platform: String, query: UnblockQuery) -> String? {
        switch platform {
        case "wy":
            return query.lxPlatform == "wy" ? query.lxPlatformID : nil
        case "tx":
            return query.qqMid ?? (query.lxPlatform == "tx" ? query.lxPlatformID : nil)
        case "kg":
            return query.kugouHash ?? (query.lxPlatform == "kg" ? query.lxPlatformID : nil)
        case "kw", "mg", "qs":
            return query.lxPlatform == platform ? query.lxPlatformID : nil
        default:
            return nil
        }
    }

    /// The LX `musicInfo` for one platform, built only from IDs the track
    /// already carries (from custom-source search). No official lookup runs
    /// here: a platform without a carried ID simply has no address to ask
    /// for, and the next platform in `platforms(for:declared:)` is tried.
    /// Scripts read the ID through `songmid`/`id` (`hash` for KuGou).
    static func musicInfo(platform: String, query: UnblockQuery) -> [String: Any]? {
        guard let id = carriedID(for: platform, query: query), !id.isEmpty else { return nil }
        var info: [String: Any] = [
            "name": query.title,
            "singer": query.artists.joined(separator: "、"),
            "albumName": query.album,
            "interval": interval(query.durationMS),
            "source": platform,
            "img": "",
            "albumId": "",
            "types": [] as [Any],
            "_types": [:] as [String: Any],
            "typeUrl": [:] as [String: Any],
        ]
        info["songmid"] = id
        info["id"] = id
        switch platform {
        case "tx":
            info["strMediaMid"] = query.qqMediaMid ?? id
            info["songId"] = query.platformSongID ?? 0
        case "kg":
            info["hash"] = id.uppercased()
            info["songmid"] = query.kugouAlbumAudioID ?? id.uppercased()
            info["albumAudioId"] = query.kugouAlbumAudioID ?? ""
        default:
            break
        }
        return info
    }

    private static func interval(_ durationMS: Int) -> String {
        let seconds = max(0, durationMS / 1000)
        return String(format: "%02d:%02d", seconds / 60, seconds % 60)
    }

    // MARK: - Stream check

    private static let probeSession: URLSession = {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.httpCookieStorage = nil
        configuration.httpShouldSetCookies = false
        configuration.timeoutIntervalForRequest = 6
        return URLSession(configuration: configuration)
    }()

    /// Reads the first bytes of the address to learn its format and size, and
    /// drops previews: a short file over a full-length track reads as a very
    /// low bitrate. Servers that refuse the probe still get to play — unless
    /// they answered 4xx/5xx, which is a definite dead link (see `probe`).
    static func stream(_ address: String, durationMS: Int) async -> UnblockStream? {
        guard let url = URL(string: address) else { return nil }
        let outcome = await probe(url)
        if case .dead = outcome {
            // The server answered 4xx/5xx: this address is dead. Return
            // nil so the caller tries the next tier or the next source
            // instead of handing the player a link that can never load.
            return nil
        }
        guard case .live(let probe) = outcome else {
            // No HTTP response at all (network error, timeout, DNS
            // failure): the address may still play, keep the old behavior
            // of returning it as-is.
            return UnblockStream(url: url, quality: nil)
        }
        let seconds = Double(durationMS) / 1000
        let bitrate = AudioQualityOption.estimatedBitrate(byteCount: probe.byteCount, durationSeconds: seconds)
        if let bitrate, bitrate < minimumBitrate { return nil }
        let served = AudioQualityCheck.flacTier(header: probe.header)
            ?? AudioQualityCheck.lossyTier(bitrate: bitrate.map { $0 * 0.95 })
        let title = served.map {
            AudioQualityOption.unifiedTitle(quality: $0, reportedBitrate: nil,
                                            byteCount: probe.byteCount, durationSeconds: seconds)
        }
        return UnblockStream(url: url, quality: served, bitrate: bitrate.map { Int($0) }, title: title)
    }

    private struct Probe {
        let header: Data
        let byteCount: Double?
    }

    /// What the address probe found. `.dead` is only used when the server
    /// actually answered 4xx/5xx; anything else without a usable response
    /// is `.unreachable`, which the caller treats as "maybe playable".
    private enum ProbeOutcome {
        case unreachable
        case dead
        case live(Probe)
    }

    private static func probe(_ url: URL) async -> ProbeOutcome {
        var request = URLRequest(url: url, timeoutInterval: 6)
        request.setValue("bytes=0-41", forHTTPHeaderField: "Range")
        request.setValue("Mozilla/5.0", forHTTPHeaderField: "User-Agent")
        guard let (bytes, response) = try? await probeSession.bytes(for: request),
              let http = response as? HTTPURLResponse else { return .unreachable }
        guard (200...299).contains(http.statusCode) else {
            // A 4xx/5xx answer is a definite dead link. Other non-2xx
            // codes (the session follows redirects, so a 3xx here is not
            // evidence the file is gone) leave the address alone.
            return (400...599).contains(http.statusCode) ? .dead : .unreachable
        }
        var header = Data()
        do {
            for try await byte in bytes {
                header.append(byte)
                if header.count == 42 { break }
            }
        } catch { return .unreachable }
        let total: Double?
        if http.statusCode == 206,
           let range = http.value(forHTTPHeaderField: "Content-Range"),
           let size = range.split(separator: "/").last.flatMap({ Double($0) }) {
            total = size
        } else if http.statusCode == 200, http.expectedContentLength > 0 {
            total = Double(http.expectedContentLength)
        } else {
            total = nil
        }
        return .live(Probe(header: header, byteCount: total))
    }
}
