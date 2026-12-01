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
    /// Seconds of the race's 8-second source budget the loops may spend
    /// before handing back the fallback they already found.
    static let resolveTimeBudget: TimeInterval = 6
    /// Seconds the identity search may take: it runs inside the same 8
    /// seconds, and a 12-second platform timeout would otherwise eat the
    /// whole budget before the source loop even starts.
    static let identityTimeout: TimeInterval = 5
    /// Seconds an identity search must take to count as a real answer: an
    /// empty result faster than this is likely the shared search backend
    /// blinking, not a genuine miss, so it gets one immediate retry
    /// inside the same `identityTimeout`.
    static let identityFastEmptyThreshold: TimeInterval = 2.5
    /// UserDefaults key for the persisted identity cache (see `IdentityCache`).
    static let identityCacheDefaultsKey = "imun.identityCache"
    /// Cap on persisted identity entries; the oldest go first.
    static let identityCacheLimit = 500
    /// Seconds a failed "song x source x platform" stays skipped (batch 12,
    /// Alger `CacheManager` failed cache): the shared kw backend blinks for
    /// minutes at a time, so a platform that just failed is not hammered on
    /// the next resolve; 60 seconds later it is tried again on its own.
    static let failedAttemptTTL: TimeInterval = 60
    /// Seconds to wait before retrying one failed `musicURL` call (batch 12,
    /// Alger `RetryHelper` with fewer retries: one retry, not two).
    static let musicURLRetryDelay: TimeInterval = 1

    func isAvailable() async -> Bool {
        await CustomSourceStore.shared.hasEnabledSources
    }

    func isSignedIn() async -> Bool { false }

    /// The `UnblockSource` entry point: initial playback and prefetch
    /// always walk the serial loop with 128k first (speed-first), via
    /// `tokensForStandardPreference`. `quality` is intentionally ignored
    /// here: the tier order is fixed. The player's quality menu goes
    /// through the purpose-aware entry point below instead, so picking
    /// a tier there still honors what was asked for.
    func resolve(_ query: UnblockQuery, quality: AudioQuality) async throws -> UnblockStream? {
        return try await resolve(query, tokensForDeclared: { Self.tokensForStandardPreference(declared: $0) })
    }

    /// The purpose-aware entry point, used by `UnblockResolver.attempt`:
    /// the player's quality menu picks a tier explicitly, so a
    /// `.qualitySwitch` resolve honors the tier it was asked for (the
    /// batch-5 behaviour: the serial loop with `tokens(for: quality)`);
    /// every other purpose uses the fixed speed-first order above on
    /// iOS. macOS always honors the tier it was asked for, exactly as
    /// batch 5 did.
    func resolve(_ query: UnblockQuery, quality: AudioQuality, purpose: UnblockResolver.Purpose) async throws -> UnblockStream? {
        #if os(iOS)
        if purpose == .qualitySwitch {
            return try await resolve(query, tokensForDeclared: { Self.tokens(for: quality, declared: $0) })
        }
        return try await resolve(query, quality: quality)
        #else
        return try await resolve(query, tokensForDeclared: { Self.tokens(for: quality, declared: $0) })
        #endif
    }

    /// The preference-free implementation, used by the entry point above
    /// and by `qualityOptions` (which must enumerate every tier the
    /// source serves, not just the speed-first ones).
    private func resolve(_ query: UnblockQuery, tokensForDeclared: ([String]) -> [String]) async throws -> UnblockStream? {
        // The race in UnblockResolver caps one source at 8 seconds, so the
        // loops below must not run past ~6 seconds: past that point the race
        // would cancel us anyway, and the fallback already found would be
        // thrown away with the cancellation.
        let resolveStart = Date()
        // Official tracks carry no LX platform ID, so there is nothing to
        // ask the scripts for yet. Look the recording up once in the custom
        // sources (cached per song) and resolve with the ID that comes back;
        // the loops below then run exactly as they do for search results.
        var query = query
        // Bitrate probes estimate against the track length; the source's own
        // duration (when the identity lookup found one) is closer to the
        // file actually served than the official length.
        var probeDurationMS = query.durationMS
        if !Self.hasCarriedID(query) {
            if let found = try await Self.resolveIdentity(for: query) {
                query.lxPlatform = found.platform
                query.lxPlatformID = found.id
                if found.durationMS > 0 { probeDurationMS = found.durationMS }
            }
        }
        let ids = await CustomSourceStore.shared.enabledSources.map(\.id)
        // Failed-attempt key base: the same normalized "title||artist" the
        // identity cache uses, so a recording is recognised across launches
        // and across the official-track / search-result shapes.
        let songKey = Self.identityCacheKey(for: query)
        var lastError: Error?
        // A stream whose probe never answered: keep it as a fallback and
        // keep looking for a probe-confirmed one. Only when nothing live
        // turns up is the fallback handed to the player — it may still play,
        // so the old "no response returns as-is" guarantee is kept.
        var fallback: UnblockStream?
        for sourceID in ids {
            try Task.checkCancellation()
            // Past the time budget with a fallback in hand: hand it over
            // instead of opening another source the race would cancel.
            if fallback != nil, Date().timeIntervalSince(resolveStart) > Self.resolveTimeBudget {
                return fallback
            }
            let runtime: LXScriptRuntime
            let capabilities: LXScriptRuntime.Capabilities
            do {
                (runtime, capabilities) = try await CustomSourceStore.shared.runtime(for: sourceID)
            } catch is CancellationError {
                throw CancellationError()
            } catch {
                lastError = error
                continue
            }
            for platform in Self.platforms(for: query, declared: capabilities) {
                try Task.checkCancellation()
                // Batch 12: this song x source x platform failed within the
                // last minute (see the catch below) — skip it on this
                // resolve instead of hammering the same blinking backend.
                // The check runs once per platform, before the tier loop,
                // so recording a failure mid-loop never cuts short the
                // tiers still to try in this same resolve.
                let failedKey = "\(songKey)||\(sourceID)||\(platform)"
                if Self.failedCache.isFailed(failedKey) { continue }
                guard let info = Self.musicInfo(platform: platform, query: query) else { continue }
                // A tier is a per-track lottery: a dead 320k link must not
                // hide a live 128k link for the same song on the same
                // platform, so step down one tier at a time before moving
                // on to the next platform.
                for token in tokensForDeclared(capabilities[platform] ?? []) {
                    try Task.checkCancellation()
                    // Past the time budget with a fallback in hand: hand it
                    // over instead of opening another candidate the race
                    // would cancel before it answers.
                    if fallback != nil, Date().timeIntervalSince(resolveStart) > Self.resolveTimeBudget {
                        return fallback
                    }
                    do {
                        // No retry once a fallback stream is in hand: a
                        // second attempt that hangs would burn the remaining
                        // budget and the race would throw the fallback away
                        // with the cancellation.
                        let rawAddress = try await Self.musicURLWithRetry(
                            runtime: runtime, platform: platform, quality: token,
                            musicInfo: info, resolveStart: resolveStart,
                            allowRetry: fallback == nil)
                        // Batch 12: some scripts answer with an API endpoint
                        // (302 / JSON) instead of a playable URL — resolve it
                        // to the real address before the probe sees it.
                        let address = try await Self.resolveAudioUrl(rawAddress)
                        switch try await Self.checkedStream(address, durationMS: probeDurationMS) {
                        case .live(let stream):
                            return stream
                        case .unreachable(let stream):
                            if fallback == nil { fallback = stream }
                        case .dead:
                            break
                        }
                    } catch is CancellationError {
                        throw CancellationError()
                    } catch {
                        // Batch 12: remember this song x source x platform
                        // for a minute — the next resolve skips it (see the
                        // check at the top of the platform loop). A dead
                        // address from `checkedStream` does not land here:
                        // that is a dead link, not a failing backend, and
                        // the next tier is still worth trying.
                        Self.failedCache.record(failedKey)
                        lastError = error
                    }
                }
            }
        }
        if let fallback { return fallback }
        // An error means "try again later"; only a clean miss is remembered.
        if let lastError { throw lastError }
        return nil
    }

    func qualityOptions(_ query: UnblockQuery) async throws -> [AudioQualityOption] {
        var options: [AudioQualityOption] = []
        for tier: AudioQuality in [.standard, .exhigh, .lossless, .hires] {
            guard let stream = try? await resolve(query, tokensForDeclared: { Self.tokens(for: tier, declared: $0) }), let served = stream.quality,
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

    /// Quality tokens for initial playback and prefetch (speed-first):
    /// 128k first, then 320k, filtered to what the script declares. When the
    /// script declares neither — or nothing at all — fall back to
    /// `tokens(for: .standard, declared:)`, which returns the wanted tier
    /// ([128k] for an undeclared script, the lowest declared tier
    /// otherwise), so a platform is never skipped for having no listed tier.
    static func tokensForStandardPreference(declared: [String]) -> [String] {
        let preferred = ["128k", "320k"].filter(declared.contains)
        return preferred.isEmpty ? tokens(for: .standard, declared: declared) : preferred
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

    // MARK: - Identity lookup for official tracks

    /// Whether the track already carries an ID any platform can be asked
    /// with. Search results carry one (`lxPlatform`/`lxPlatformID`, or a
    /// QQ/KuGou ID); official tracks carry none, so they need one identity
    /// lookup before the source loop can ask for anything.
    private static func hasCarriedID(_ query: UnblockQuery) -> Bool {
        // An empty-string ID is no ID at all: musicInfo refuses it, so it
        // must not count as "carried" or the lookup is skipped and every
        // platform comes back empty.
        ["wy", "tx", "kg", "kw", "mg", "qs"].contains { carriedID(for: $0, query: query)?.isEmpty == false }
    }

    /// Cache key: normalized "title‖artist", so the same recording reuses
    /// one lookup across launches (see `IdentityCache`).
    private static func identityCacheKey(for query: UnblockQuery) -> String {
        let title = AggregatedSearchService.normalized(query.title)
        let artist = query.artists.first.map { AggregatedSearchService.normalized($0) } ?? ""
        return "\(title)‖\(artist)"
    }

    private static let identityCache = IdentityCache()

    /// Clears cached identity lookups, on disk as well as in memory:
    /// called when the source list changes, so a recording is never stuck
    /// with an ID from a source that is gone.
    static func clearIdentityCache() {
        identityCache.removeAll()
    }

    /// The title of the track whose most recent identity search came back
    /// empty, so the player can say so instead of repeating Qishui's
    /// trial-fragment line. A single slot, guarded by a lock; `take`
    /// clears it, so a stale title can never be blamed on the next song —
    /// and the player only uses it when the title matches the track that
    /// failed.
    private static let lastEmptyIdentitySearch = LastEmptyIdentitySearch()

    /// The title recorded by the last empty identity search, if any.
    /// Reading clears it: each empty search may explain exactly one failure.
    static func takeEmptyIdentitySearchTitle() -> String? {
        lastEmptyIdentitySearch.take()
    }

    private final class LastEmptyIdentitySearch: @unchecked Sendable {
        private let lock = NSLock()
        private var title: String?

        func record(title: String) {
            lock.lock()
            defer { lock.unlock() }
            self.title = title
        }

        func take() -> String? {
            lock.lock()
            defer { lock.unlock() }
            let title = self.title
            self.title = nil
            return title
        }
    }

    /// Finds the recording in the custom sources and returns the platform
    /// song ID the scripts need, plus the source's own duration for the
    /// bitrate probe. Exact title + artist first, then exact title only;
    /// anything else returns nil — a fuzzy pick would hand the player a
    /// different song under this track's name. A miss is not cached: the
    /// sources may answer later. The lookup runs once per song; repeats
    /// hit the cache above. An empty answer that arrives in under
    /// `identityFastEmptyThreshold` is retried once inside the same
    /// timeout; a final empty answer is recorded (see
    /// `takeEmptyIdentitySearchTitle`) so the player can name it.
    ///
    /// The search is capped at `identityTimeout`: the race gives this
    /// source 8 seconds in total, and a 12-second platform timeout would
    /// otherwise eat the whole budget before the source loop starts.
    /// A timed-out search counts as no identity, not an error.
    private static func resolveIdentity(for query: UnblockQuery) async throws -> (platform: String, id: String, durationMS: Int)? {
        let key = identityCacheKey(for: query)
        if let cached = identityCache.get(key) { return cached }
        try Task.checkCancellation()
        let hits: [SourcedTrack]
        do {
            hits = try await Self.withTimeout(Self.identityTimeout) {
                let started = Date()
                let first = await AggregatedSearchService.search(keyword: query.title, limit: 10)
                // An empty answer that arrived fast is likely the shared
                // search backend blinking, not a genuine miss: one retry,
                // inside the same 5-second budget. The retry's answer
                // stands even if it is empty again.
                guard first.isEmpty, Date().timeIntervalSince(started) < Self.identityFastEmptyThreshold else {
                    return first
                }
                try Task.checkCancellation()
                return await AggregatedSearchService.search(keyword: query.title, limit: 10)
            }
        } catch is CancellationError {
            throw CancellationError()
        } catch {
            return nil
        }
        try Task.checkCancellation()
        // An empty search is the one failure the player can name honestly
        // ("音乐源里没找到这首歌", the same line the explore page shows
        // for an empty result) instead of repeating Qishui's
        // trial-fragment line. A non-empty search that merely fails to
        // match exactly records nothing: that is a different failure.
        // Recorded after the cancellation check, so a cancelled lookup
        // never leaves a stale empty mark behind.
        if hits.isEmpty {
            Self.lastEmptyIdentitySearch.record(title: query.title)
        }
        let wantTitle = titleCore(query.title)
        let wantArtist = query.artists.first.map { AggregatedSearchService.normalized($0) } ?? ""
        let exactPair = !wantArtist.isEmpty ? hits.first {
            titleCore($0.title) == wantTitle
                && AggregatedSearchService.normalized($0.artist) == wantArtist
        } : nil
        // Only an exact title match is accepted: a fuzzy pick would hand the
        // player a different song under this track's name. (The merged hits
        // are already ordered exact-title-first, so the first exact hit is
        // the right one.)
        let pick = exactPair
            ?? hits.first { titleCore($0.title) == wantTitle }
        guard let pick else { return nil }
        let found = (platform: pick.platform, id: pick.platformSongID, durationMS: pick.durationMS)
        identityCache.set(key, found)
        return found
    }

    /// The comparable core of a title: version markers are stripped from
    /// both sides before comparing ("晴天 (Live)" and "晴天" are the same
    /// recording), so a versioned title still matches its plain form. Only
    /// bracketed groups, "feat./ft." tails and a trailing " - Remaster…"
    /// tail are removed; the core itself must still match exactly, so a
    /// different song never matches.
    private static func titleCore(_ raw: String) -> String {
        var text = raw
        // Bracketed version markers: (Live), [Remaster], （现场）, 【DJ版】.
        text = text.replacingOccurrences(
            of: "\\s*[\\(\\[（【][^\\)\\]）】]*[\\)\\]）】]",
            with: "", options: .regularExpression)
        // "feat. X" / "ft. X" / "featuring X" tails.
        text = text.replacingOccurrences(
            of: "\\s*(feat\\.?|ft\\.?|featuring)\\b.*$",
            with: "", options: [.regularExpression, .caseInsensitive])
        // Trailing " - Remaster…" / " - Live…" tails.
        text = text.replacingOccurrences(
            of: "\\s+-\\s*(remaster(ed)?|live|acoustic|demo|instrumental)\\b.*$",
            with: "", options: [.regularExpression, .caseInsensitive])
        return AggregatedSearchService.normalized(text)
    }

    /// Runs `operation` with a deadline: whichever finishes first wins, the
    /// other is cancelled. A timeout throws `TimeoutError.timedOut`.
    private static func withTimeout<T: Sendable>(_ seconds: TimeInterval, _ operation: @escaping @Sendable () async throws -> T) async throws -> T {
        try await withThrowingTaskGroup(of: T.self) { group in
            group.addTask { try await operation() }
            group.addTask {
                try await Task.sleep(nanoseconds: UInt64(seconds * 1_000_000_000))
                throw TimeoutError.timedOut
            }
            defer { group.cancelAll() }
            guard let result = try await group.next() else { throw TimeoutError.timedOut }
            return result
        }
    }

    private enum TimeoutError: Error {
        case timedOut
    }

    /// Identity lookups persisted across launches, so a recording the
    /// sources already identified keeps playing when the shared search
    /// backend is down. Stored in UserDefaults as an ordered Codable
    /// array (insertion order is kept so the oldest entries can be
    /// dropped first); a corrupt or wrongly-shaped value reads as an
    /// empty cache, never a crash. Only hits are stored, never misses.
    /// `resolve` can run on several tracks at once (prefetch), so the
    /// dictionary sits behind a lock.
    private final class IdentityCache: @unchecked Sendable {
        private struct StoredIdentity: Codable {
            let key: String
            let platform: String
            let id: String
            let durationMS: Int
        }

        private let lock = NSLock()
        private var entries: [String: (platform: String, id: String, durationMS: Int)] = [:]
        /// Insertion order of `entries`, oldest first, for the FIFO cap.
        private var order: [String] = []

        init() {
            loadFromDisk()
        }

        func get(_ key: String) -> (platform: String, id: String, durationMS: Int)? {
            lock.lock()
            defer { lock.unlock() }
            return entries[key]
        }

        func set(_ key: String, _ value: (platform: String, id: String, durationMS: Int)) {
            lock.lock()
            defer { lock.unlock() }
            if entries[key] == nil {
                order.append(key)
                while order.count > CustomUnblockSource.identityCacheLimit, let oldest = order.first {
                    order.removeFirst()
                    entries.removeValue(forKey: oldest)
                }
            }
            entries[key] = value
            saveToDisk()
        }

        func removeAll() {
            lock.lock()
            defer { lock.unlock() }
            entries.removeAll()
            order.removeAll()
            UserDefaults.standard.removeObject(forKey: CustomUnblockSource.identityCacheDefaultsKey)
        }

        /// Reads the persisted entries; anything unreadable is an empty cache.
        private func loadFromDisk() {
            guard let data = UserDefaults.standard.data(forKey: CustomUnblockSource.identityCacheDefaultsKey),
                  let stored = try? JSONDecoder().decode([StoredIdentity].self, from: data) else { return }
            for record in stored {
                guard entries[record.key] == nil else { continue }
                entries[record.key] = (platform: record.platform, id: record.id, durationMS: record.durationMS)
                order.append(record.key)
            }
            // A hand-edited or older value past the cap is trimmed to the
            // newest entries rather than kept whole.
            while order.count > CustomUnblockSource.identityCacheLimit, let oldest = order.first {
                order.removeFirst()
                entries.removeValue(forKey: oldest)
            }
        }

        /// Called with the lock held.
        private func saveToDisk() {
            let stored = order.compactMap { key in
                entries[key].map { StoredIdentity(key: key, platform: $0.platform, id: $0.id, durationMS: $0.durationMS) }
            }
            guard let data = try? JSONEncoder().encode(stored) else { return }
            UserDefaults.standard.set(data, forKey: CustomUnblockSource.identityCacheDefaultsKey)
        }
    }

    // MARK: - Batch 12: retry, failed cache, API-endpoint URLs (Alger)

    /// One retry of a failed `musicURL` call, after `musicURLRetryDelay`.
    /// Only for fast failures: a hanging call is cut off by the race's
    /// cancellation instead (it surfaces as `CancellationError`, which is
    /// rethrown without retrying). No retry past the resolve time budget —
    /// the race would cancel the second attempt anyway.
    private static func musicURLWithRetry(
        runtime: LXScriptRuntime, platform: String, quality: String,
        musicInfo: [String: Any], resolveStart: Date, allowRetry: Bool
    ) async throws -> String {
        do {
            return try await runtime.musicURL(platform: platform, quality: quality, musicInfo: musicInfo)
        } catch is CancellationError {
            throw CancellationError()
        } catch {
            guard allowRetry,
                  Date().timeIntervalSince(resolveStart) < Self.resolveTimeBudget else { throw error }
            try await Task.sleep(nanoseconds: UInt64(Self.musicURLRetryDelay * 1_000_000_000))
            try Task.checkCancellation()
            return try await runtime.musicURL(platform: platform, quality: quality, musicInfo: musicInfo)
        }
    }

    private static let failedCache = FailedAttemptCache()

    /// "Song x source x platform" failures, remembered for
    /// `failedAttemptTTL` so a blinking backend is not hammered on every
    /// resolve. In-memory only, like Alger's failed cache: a restart (or
    /// the 60 seconds passing) clears it, so a source is never judged dead
    /// for longer than a minute. Same lock pattern as `IdentityCache`.
    private final class FailedAttemptCache: @unchecked Sendable {
        private let lock = NSLock()
        private var entries: [String: Date] = [:]

        func isFailed(_ key: String) -> Bool {
            lock.lock()
            defer { lock.unlock() }
            guard let at = entries[key] else { return false }
            if Date().timeIntervalSince(at) < CustomUnblockSource.failedAttemptTTL { return true }
            entries.removeValue(forKey: key)
            return false
        }

        func record(_ key: String) {
            lock.lock()
            defer { lock.unlock() }
            entries[key] = Date()
            let cutoff = Date().addingTimeInterval(-CustomUnblockSource.failedAttemptTTL)
            entries = entries.filter { $0.value > cutoff }
        }
    }

    private static let resolveSession: URLSession = {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.httpCookieStorage = nil
        configuration.httpShouldSetCookies = false
        configuration.timeoutIntervalForRequest = 5
        return URLSession(configuration: configuration)
    }()

    /// Turns an API-endpoint answer into a playable URL (Alger
    /// `LxMusicStrategy.resolveAudioUrl`). Scripts sometimes return an
    /// endpoint instead of audio: a 302 whose `Location` is the file, or a
    /// JSON body carrying the URL. Anything unrecognised — or any failure —
    /// returns the original address untouched, so the probe (which already
    /// follows redirects) still gets its chance. Only cancellation throws.
    private static func resolveAudioUrl(_ address: String) async throws -> String {
        guard let url = URL(string: address),
              address.contains("/api/") || (address.contains("?") && address.contains("type=url"))
        else { return address }
        // HEAD first: a 302 Location is the answer without downloading a body.
        do {
            var head = URLRequest(url: url, timeoutInterval: 3)
            head.httpMethod = "HEAD"
            head.setValue("Mozilla/5.0", forHTTPHeaderField: "User-Agent")
            let (_, headResponse) = try await resolveSession.data(for: head)
            if let http = headResponse as? HTTPURLResponse,
               (300...399).contains(http.statusCode),
               let location = http.value(forHTTPHeaderField: "Location"), !location.isEmpty {
                return URL(string: location, relativeTo: url)?.absoluteString ?? location
            }
        } catch is CancellationError {
            throw CancellationError()
        } catch {
            // HEAD refused (405 and friends) is not evidence: fall through
            // to GET, which follows redirects on its own.
        }
        try Task.checkCancellation()
        do {
            var get = URLRequest(url: url, timeoutInterval: 5)
            get.setValue("Mozilla/5.0", forHTTPHeaderField: "User-Agent")
            let (data, response) = try await resolveSession.data(for: get)
            guard let http = response as? HTTPURLResponse,
                  (200...299).contains(http.statusCode) else { return address }
            let contentType = (http.value(forHTTPHeaderField: "Content-Type") ?? "").lowercased()
            if contentType.contains("audio/") || contentType.contains("application/octet-stream") {
                return http.url?.absoluteString ?? address
            }
            if contentType.contains("json"), let extracted = Self.audioURL(fromJSONData: data) {
                return extracted
            }
            return address
        } catch is CancellationError {
            throw CancellationError()
        } catch {
            return address
        }
    }

    /// Pulls a URL out of a JSON body: `url`, `data.url`, then the other
    /// field names Alger accepts (`audio_url` / `link` / `src`).
    private static func audioURL(fromJSONData data: Data) -> String? {
        guard let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return nil }
        if let url = json["url"] as? String, !url.isEmpty { return url }
        if let nested = json["data"] as? [String: Any],
           let url = nested["url"] as? String, !url.isEmpty { return url }
        for key in ["audio_url", "link", "src"] {
            if let url = json[key] as? String, !url.isEmpty { return url }
        }
        return nil
    }

    // MARK: - Stream check

    private static let probeSession: URLSession = {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.httpCookieStorage = nil
        configuration.httpShouldSetCookies = false
        configuration.timeoutIntervalForRequest = 2
        return URLSession(configuration: configuration)
    }()

    /// What the address probe found, with the outcome attached so the caller
    /// can tell a confirmed-live address from one that never answered.
    private enum StreamCheck {
        case live(UnblockStream)
        case unreachable(UnblockStream)
        case dead
    }

    /// Reads the first bytes of the address to learn its format and size, and
    /// drops previews: a short file over a full-length track reads as a very
    /// low bitrate. Servers that refuse the probe still get to play — unless
    /// they answered 4xx/5xx, which is a definite dead link (see `probe`).
    private static func checkedStream(_ address: String, durationMS: Int) async throws -> StreamCheck {
        guard let url = URL(string: address) else { return .dead }
        let outcome = try await probe(url)
        if case .dead = outcome {
            // The server answered 4xx/5xx: this address is dead. Return
            // nil so the caller tries the next tier or the next source
            // instead of handing the player a link that can never load.
            return .dead
        }
        guard case .live(let probe) = outcome else {
            // No HTTP response at all (network error, timeout, DNS
            // failure): the address may still play, keep the old behavior
            // of returning it as-is.
            return .unreachable(UnblockStream(url: url, quality: nil))
        }
        let seconds = Double(durationMS) / 1000
        let bitrate = AudioQualityOption.estimatedBitrate(byteCount: probe.byteCount, durationSeconds: seconds)
        if let bitrate, bitrate < minimumBitrate { return .dead }
        let served = AudioQualityCheck.flacTier(header: probe.header)
            ?? AudioQualityCheck.lossyTier(bitrate: bitrate.map { $0 * 0.95 })
        let title = served.map {
            AudioQualityOption.unifiedTitle(quality: $0, reportedBitrate: nil,
                                            byteCount: probe.byteCount, durationSeconds: seconds)
        }
        return .live(UnblockStream(url: url, quality: served, bitrate: bitrate.map { Int($0) }, title: title))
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

    private static func probe(_ url: URL) async throws -> ProbeOutcome {
        // Two seconds is enough: live and dead answers arrive in under a
        // second in practice, and a hanging server used to burn the full
        // old 6s on every candidate before the player ever heard a note.
        var request = URLRequest(url: url, timeoutInterval: 2)
        request.setValue("bytes=0-41", forHTTPHeaderField: "Range")
        request.setValue("Mozilla/5.0", forHTTPHeaderField: "User-Agent")
        guard let (bytes, response) = try? await probeSession.bytes(for: request),
              let http = response as? HTTPURLResponse else {
            // A cancelled probe looks exactly like a dead network: tell the
            // two apart, or a cancelled resolve would hand back a fallback
            // stream instead of stopping.
            try Task.checkCancellation()
            return .unreachable
        }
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
        } catch {
            try Task.checkCancellation()
            return .unreachable
        }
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

    // MARK: - Strict address verification (health check)

    /// A dedicated session for address verification: 6 seconds, like
    /// Coda's probeURL. Playback's `probeSession` stays at 2 seconds —
    /// a hanging server must not burn 6s on every playback candidate.
    private static let verificationSession: URLSession = {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.httpCookieStorage = nil
        configuration.httpShouldSetCookies = false
        configuration.timeoutIntervalForRequest = 6
        return URLSession(configuration: configuration)
    }()

    /// Strictly verifies one playback address: it must answer 2xx, be
    /// audio iOS can play, and not be a preview/placeholder file. This
    /// is the health check's verdict — unlike `checkedStream`, a failure
    /// here means "dead", never "maybe playable". Ported from Coda's
    /// `probeURL`, so the two apps report the same verdicts for the
    /// same source.
    static func probeURL(_ address: String, durationMS: Int) async -> URLProbeOutcome {
        guard let url = URL(string: address),
              ["http", "https"].contains(url.scheme?.lowercased() ?? "") else { return .invalidURL }
        var request = URLRequest(url: url, timeoutInterval: 6)
        request.setValue("bytes=0-41", forHTTPHeaderField: "Range")
        request.setValue("Mozilla/5.0", forHTTPHeaderField: "User-Agent")
        let bytes: URLSession.AsyncBytes
        let response: URLResponse
        do {
            (bytes, response) = try await verificationSession.bytes(for: request)
        } catch let error as URLError where error.code == .timedOut {
            return .timeout
        } catch {
            return .network(SourceHealth.oneLine(error.localizedDescription))
        }
        guard let http = response as? HTTPURLResponse else {
            return .network(URLError(.badServerResponse).localizedDescription)
        }
        guard (200...299).contains(http.statusCode) else { return .deadHTTP(status: http.statusCode) }
        // Content-type gate: the URL suffix first, the MIME type when the
        // server sends none. The label prefers the suffix (".ogg") so the
        // row can name the format.
        let mimeType = http.mimeType?.lowercased()
        let suffix = url.pathExtension.lowercased()
        if ["ogg", "opus", "ogv", "webm"].contains(suffix) {
            return .notAudio(contentType: ".\(suffix)")
        }
        if let mimeType, mimeType == "audio/ogg" || mimeType == "audio/opus" || mimeType.hasPrefix("video/") {
            return .notAudio(contentType: mimeType)
        }
        // Read the first bytes, like probe(_:) does; a failure here is a
        // timeout or a network error, not a bad address.
        do {
            var count = 0
            for try await _ in bytes {
                count += 1
                if count == 42 { break }
            }
        } catch let error as URLError where error.code == .timedOut {
            return .timeout
        } catch {
            return .network(SourceHealth.oneLine(error.localizedDescription))
        }
        // Placeholder gate: a short file over a full-length track reads as a
        // very low bitrate (the 181 KB voice clip for a 4-minute song is
        // ~6 kbps). Total size comes from Content-Range (206) or
        // Content-Length (200), same as probe(_:); unknown size skips the gate.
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
        if let total {
            if durationMS > 0 {
                let seconds = Double(durationMS) / 1000
                if seconds > 0, total * 8 / seconds < minimumBitrate { return .placeholder }
            } else if total < Double(SourceHealth.placeholderByteFloor) {
                return .placeholder
            }
        }
        return .playable(byteCount: total, contentType: http.mimeType)
    }
}
