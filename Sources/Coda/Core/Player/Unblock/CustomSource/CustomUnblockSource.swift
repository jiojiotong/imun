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
    /// Seconds one lossless tier may race before the resolver falls to
    /// the next tier down. The deadline caps the whole tier, not each
    /// candidate: a candidate that starts late is still cut off by it,
    /// so a tier never costs more than this even with many candidates.
    static let losslessTierTimeout: TimeInterval = 3
    /// Seconds one lossless candidate's address fetch + probe may take.
    /// A hanging address fetch is the long pole (a dead flac address can
    /// sit for 8 seconds); a candidate that misses this is dead for this
    /// tier only, never for the whole resolve.
    static let losslessCandidateTimeout: TimeInterval = 3
    /// UserDefaults key for the persisted identity cache (see `IdentityCache`).
    static let identityCacheDefaultsKey = "imun.identityCache"
    /// Cap on persisted identity entries; the oldest go first.
    static let identityCacheLimit = 500
    /// UserDefaults key for the source quality preference (written by
    /// `SettingsManager`; read here directly because `SettingsManager` is
    /// `@MainActor` and `resolve` runs on the cooperative pool).
    static let sourceQualityPreferenceKey = "imun.sourceQualityPreference"

    func isAvailable() async -> Bool {
        await CustomSourceStore.shared.hasEnabledSources
    }

    func isSignedIn() async -> Bool { false }

    /// The `UnblockSource` entry point: the tier list follows the user's
    /// source-quality preference, not the quality the caller asked for.
    /// The preference is read straight from UserDefaults — SettingsManager
    /// is `@MainActor` and `resolve` runs on the cooperative pool, so it
    /// must not be touched here. `"lossless"` races the tiers in parallel
    /// (`resolveLossless`, flac first, then 320k, then 128k); anything else
    /// (including an unset key) walks the serial loop with 128k first.
    /// `quality` is intentionally ignored here: the preference decides
    /// the tiers.
    func resolve(_ query: UnblockQuery, quality: AudioQuality) async throws -> UnblockStream? {
        if UserDefaults.standard.string(forKey: Self.sourceQualityPreferenceKey) == "lossless" {
            return try await resolveLossless(query)
        }
        return try await resolve(query, tokensForDeclared: { Self.tokensForStandardPreference(declared: $0) })
    }

    /// The purpose-aware entry point, used by `UnblockResolver.attempt`:
    /// the player's quality menu picks a tier explicitly, so a
    /// `.qualitySwitch` resolve honors the tier it was asked for (the
    /// batch-5 behaviour: the serial loop with `tokens(for: quality)`);
    /// every other purpose follows the home-page source-quality preference
    /// on iOS. macOS has no preference switch, so it always honors the
    /// tier it was asked for, exactly as batch 5 did.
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
    /// source serves, not just the preferred ones).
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
                        let address = try await runtime.musicURL(platform: platform, quality: token, musicInfo: info)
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

    // MARK: - Lossless parallel race

    /// The lossless-preference resolve: tiers race in parallel instead of
    /// walking sources one by one. A serial walk burns the whole 8-second
    /// race budget on the first sources' dead flac addresses (one dead flac
    /// fetch hangs ~8 seconds, the next source's ~4), so the fastest live
    /// flac — often from the last source in line — never gets a turn. Here
    /// each tier (flac, then 320k, then 128k) runs all its candidates at
    /// once: the first probe-confirmed stream wins at once, and a tier
    /// with no live stream falls through after at most
    /// `losslessTierTimeout` seconds. The standard preference never comes
    /// here: it keeps the serial loop above, byte for byte.
    ///
    /// Fallback and budget semantics match the serial loop: an address
    /// whose probe never answers is kept as the fallback (the first one
    /// in serial-visit order, across tiers), and once a fallback exists
    /// and 6 seconds are spent, the next tier hands the fallback over
    /// instead of opening another tier the race would cancel. A resolve
    /// that finds nothing live and nothing unreachable reports the first
    /// error it hit, exactly like the serial loop's `lastError` tail.
    private func resolveLossless(_ query: UnblockQuery) async throws -> UnblockStream? {
        let resolveStart = Date()
        // Same identity lookup as the serial loop: official tracks carry
        // no LX platform ID, so the recording is looked up once in the
        // custom sources (cached per song) before any address is asked
        // for. Kept inline here so the serial loop stays untouched.
        var query = query
        var probeDurationMS = query.durationMS
        if !Self.hasCarriedID(query) {
            if let found = try await Self.resolveIdentity(for: query) {
                query.lxPlatform = found.platform
                query.lxPlatformID = found.id
                if found.durationMS > 0 { probeDurationMS = found.durationMS }
            }
        }
        // The tiers race across sources, so the runtimes cannot be
        // fetched lazily one source at a time. `runtime(for:)` returns
        // the cached instance once loaded, so this is one load per
        // enabled source, the same work the serial loop would pay if it
        // visited every source. A source that fails to load is skipped,
        // exactly as the serial loop skips it.
        let ids = await CustomSourceStore.shared.enabledSources.map(\.id)
        var lastError: Error?
        var runtimes: [(runtime: LXScriptRuntime, capabilities: LXScriptRuntime.Capabilities)] = []
        for sourceID in ids {
            try Task.checkCancellation()
            do {
                let (runtime, capabilities) = try await CustomSourceStore.shared.runtime(for: sourceID)
                runtimes.append((runtime: runtime, capabilities: capabilities))
            } catch is CancellationError {
                throw CancellationError()
            } catch {
                lastError = error
            }
        }
        // Tier order, highest first: every token any platform serves for
        // the lossless preference, in `tokenOrder` (flac24bit, flac,
        // 320k, 128k). A platform only races the tiers it declares, via
        // `tokens(for: .lossless, declared:)` — the same filter the
        // serial loop applies.
        var tierOrder: [String] = []
        for entry in runtimes {
            for platform in Self.platforms(for: query, declared: entry.capabilities) {
                for token in Self.tokens(for: .lossless, declared: entry.capabilities[platform] ?? []) where !tierOrder.contains(token) {
                    tierOrder.append(token)
                }
            }
        }
        tierOrder.sort { (Self.tokenOrder.firstIndex(of: $0) ?? -1) > (Self.tokenOrder.firstIndex(of: $1) ?? -1) }
        var fallback: UnblockStream?
        for tier in tierOrder {
            try Task.checkCancellation()
            // Past the time budget with a fallback in hand: hand it over
            // instead of opening another tier the race would cancel.
            if fallback != nil, Date().timeIntervalSince(resolveStart) > Self.resolveTimeBudget {
                return fallback
            }
            // Candidates in serial-visit order (source, then platform):
            // the fallback is the first unreachable in this order, even
            // though the live winner is whichever answers first.
            var candidates: [(runtime: LXScriptRuntime, platform: String)] = []
            for entry in runtimes {
                for platform in Self.platforms(for: query, declared: entry.capabilities) {
                    guard Self.tokens(for: .lossless, declared: entry.capabilities[platform] ?? []).contains(tier),
                          Self.musicInfo(platform: platform, query: query) != nil else { continue }
                    candidates.append((entry.runtime, platform))
                }
            }
            guard !candidates.isEmpty else { continue }
            let tierResult = try await raceTier(candidates, tier: tier, query: query, probeDurationMS: probeDurationMS)
            if let live = tierResult.live { return live }
            if fallback == nil { fallback = tierResult.fallback }
            if lastError == nil { lastError = tierResult.error }
        }
        if let fallback { return fallback }
        // An error means "try again later"; only a clean miss is remembered.
        if let lastError { throw lastError }
        return nil
    }

    /// What one tier candidate produced. `Sendable`, so it can cross the
    /// task-group boundary; the error is not carried here (`Error` is not
    /// `Sendable`) but recorded in `FirstErrorBox` instead.
    private enum TierOutcome: Sendable {
        case live(UnblockStream)
        case unreachable(UnblockStream)
        case dead
    }

    /// One event from a tier race: a candidate finished, or the tier
    /// deadline fired.
    private enum TierEvent: Sendable {
        case candidate(index: Int, outcome: TierOutcome)
        case deadline
    }

    /// The first error a tier's candidates hit, kept for the resolve tail.
    /// Task-group children cannot return `Error`, so they record it here
    /// behind a lock instead.
    private final class FirstErrorBox: @unchecked Sendable {
        private let lock = NSLock()
        private var stored: Error?

        var error: Error? {
            lock.lock()
            defer { lock.unlock() }
            return stored
        }

        func record(_ error: Error) {
            lock.lock()
            defer { lock.unlock() }
            if stored == nil { stored = error }
        }
    }

    /// Races one tier's candidates at once: every candidate fetches its
    /// address (capped at `losslessCandidateTimeout`) and probes it, and
    /// the first probe-confirmed stream wins immediately. The tier ends
    /// when a live stream wins, every candidate has answered, or
    /// `losslessTierTimeout` fires — whichever comes first. Returns the
    /// live winner, if any; otherwise the first unreachable candidate in
    /// candidate order (the fallback) and the first error any candidate
    /// hit. A `CancellationError` is never swallowed: a cancelled
    /// candidate rethrows, and a cancelled tier rethrows, so a cut song
    /// never hands the player a stream.
    ///
    /// Concurrent calls on one runtime are safe: `LXScriptRuntime` runs
    /// all JavaScript on its own serial queue and keys every call by id,
    /// and `AggregatedSearchService` already fans `search` out across
    /// platforms of one runtime the same way.
    private func raceTier(
        _ candidates: [(runtime: LXScriptRuntime, platform: String)],
        tier: String,
        query: UnblockQuery,
        probeDurationMS: Int
    ) async throws -> (live: UnblockStream?, fallback: UnblockStream?, error: Error?) {
        let errorBox = FirstErrorBox()
        return try await withThrowingTaskGroup(of: TierEvent.self) { group in
            for (index, candidate) in candidates.enumerated() {
                group.addTask {
                    let outcome: TierOutcome
                    do {
                        outcome = try await Self.withTimeout(Self.losslessCandidateTimeout) { () async throws -> TierOutcome in
                            // `musicInfo` is recomputed here rather than
                            // captured: it returns `[String: Any]`, which
                            // must not cross into a `@Sendable` child.
                            guard let info = Self.musicInfo(platform: candidate.platform, query: query) else {
                                return TierOutcome.dead
                            }
                            let address = try await candidate.runtime.musicURL(platform: candidate.platform, quality: tier, musicInfo: info)
                            switch try await Self.checkedStream(address, durationMS: probeDurationMS) {
                            case .live(let stream): return .live(stream)
                            case .unreachable(let stream): return .unreachable(stream)
                            case .dead: return .dead
                            }
                        }
                    } catch is CancellationError {
                        throw CancellationError()
                    } catch {
                        errorBox.record(error)
                        outcome = .dead
                    }
                    return .candidate(index: index, outcome: outcome)
                }
            }
            group.addTask {
                try? await Task.sleep(nanoseconds: UInt64(Self.losslessTierTimeout * 1_000_000_000))
                return .deadline
            }
            defer { group.cancelAll() }
            var fallbackByIndex: [Int: UnblockStream] = [:]
            var remaining = candidates.count
            tierLoop: for try await event in group {
                switch event {
                case .candidate(let index, let outcome):
                    remaining -= 1
                    switch outcome {
                    case .live(let stream):
                        group.cancelAll()
                        return (live: stream, fallback: nil, error: nil)
                    case .unreachable(let stream):
                        if fallbackByIndex[index] == nil { fallbackByIndex[index] = stream }
                    case .dead:
                        break
                    }
                    if remaining == 0 {
                        group.cancelAll()
                        break tierLoop
                    }
                case .deadline:
                    group.cancelAll()
                    break tierLoop
                }
            }
            // The loop only exits on deadline or all-answered; a
            // cancellation surfaces either as a rethrown child error
            // above or here.
            try Task.checkCancellation()
            let fallback = fallbackByIndex.keys.sorted().first.flatMap { fallbackByIndex[$0] }
            return (live: nil, fallback: fallback, error: errorBox.error)
        }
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

    /// Quality tokens for the "standard" (speed-first) preference: 128k
    /// first, then 320k, filtered to what the script declares. When the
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
}
