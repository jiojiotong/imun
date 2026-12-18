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
    /// Seconds the loops may spend before handing back the fallback
    /// they already found instead of trying more tiers/platforms.
    static let resolveTimeBudget: TimeInterval = 9
    /// Seconds the identity search may take: it runs inside the same
    /// budget, and a 12-second platform timeout would otherwise eat
    /// the whole budget before the source loop even starts.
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
    /// Seconds the resolve waits for script loads before racing with the
    /// subset that is ready. Server sync can enable fifteen scripts at
    /// once; the slowest init (12s cap) must not gate the first tap.
    /// Loads that miss the deadline keep running into the store cache.
    static let loadDeadline: TimeInterval = 1.5
    /// Per-candidate cap on one `musicURL` call. A hanging backend used
    /// to hold its whole quality tier until the 15s call timeout, so
    /// lower tiers (which often answer) were never reached inside the
    /// resolver's 8s budget.
    static let candidateTimeout: TimeInterval = 4
    /// Delay before the second wave of sources joins a tier race. With
    /// fifteen server-managed sources enabled, firing every backend at
    /// once per song (plus prefetch) invites rate limiting; the last
    /// winner and the first few sources go first, the rest only join
    /// when nobody answered quickly.
    static let waveDelay: TimeInterval = 0.6
    /// Sources that start immediately in each tier race.
    static let firstWaveCount = 4
    /// Seconds the cross-platform identity fallback may take. It is
    /// prefetched concurrently with phase one and only used when the
    /// carried platform (wy/qs from the server catalog) produced
    /// nothing confirmed, restoring the tx/kg/kw chances the
    /// pre-server multi-platform catalog gave every track.
    static let identityFallbackTimeout: TimeInterval = 3
    /// UserDefaults key for the last source that served a confirmed
    /// stream, so the next resolve races it in the first wave.
    static let lastWinnerDefaultsKey = "imun.lastWinningSourceID"
    /// UserDefaults key for per-source success/failure counts (see
    /// `SourceHealthStore`), used to race proven sources first and sink
    /// chronic failures into the second wave.
    static let sourceHealthDefaultsKey = "imun.sourceHealth"
    /// Cap on each stored health count. Capping both sides means a
    /// source that failed for a week is not buried forever: once it
    /// starts answering, a bounded run of successes lifts it back,
    /// and it is never excluded outright — the second wave still
    /// tries it inside every tier deadline.
    static let sourceHealthCountCap = 20
    /// Seconds a resolved address stays reusable for the same song.
    /// The address is re-probed before reuse, so an expired link
    /// falls back to a full resolve instead of failing playback.
    static let resolvedCacheTTL: TimeInterval = 30 * 60

    /// How long one quality tier may hold the race before the next
    /// tier starts. Production playback logs (2026-12-18) show the
    /// winning source answering in 46-305ms while dead sources hang
    /// or fail fast, so the windows are sized to the winner, not to
    /// the hang: FLAC (rank 0, the preferred tier) 1.6s, Hi-Res
    /// FLAC 0.8s, 320k 1.4s, 128k 1.0s. All four tiers hanging in
    /// sequence now cost 4.8s, not 8.5s.
    static func tierDeadline(rank: Int) -> TimeInterval {
        switch rank {
        case 0: return 1.6
        case 1: return 0.8
        case 2: return 1.4
        default: return 1.0
        }
    }

    /// Start delay for one source in a tier race: the last winner and
    /// the first `firstWaveCount` sources start at once, the rest
    /// join after `waveDelay` if the race is still undecided.
    static func waveDelay(sourceOrder: Int, isLastWinner: Bool) -> TimeInterval {
        isLastWinner || sourceOrder < firstWaveCount ? 0 : waveDelay
    }

    /// Health score from a source's recorded counts: a success is
    /// worth two failures (one confirmed stream proves more than
    /// one dead candidate disproves — a source may simply not carry
    /// this song), and both counts are capped so no history is
    /// permanent. Range is -20...+40 at the current cap.
    static func healthScore(successes: Int, failures: Int) -> Int {
        min(max(successes, 0), sourceHealthCountCap) * 2
            - min(max(failures, 0), sourceHealthCountCap)
    }

    /// Indices sorted by health score, best first; ties keep the
    /// original (server list) order, so an unproven source races
    /// where the server put it and only evidence moves it.
    static func healthOrder(scores: [Int]) -> [Int] {
        scores.indices.sorted {
            scores[$0] != scores[$1] ? scores[$0] > scores[$1] : $0 < $1
        }
    }

    func isAvailable() async -> Bool {
        await CustomSourceStore.shared.hasEnabledSources
    }

    func isSignedIn() async -> Bool { false }

    /// Initial playback and prefetch prefer lossless audio. The fallback
    /// order is FLAC, Hi-Res FLAC, 320k and 128k; unsupported tiers are
    /// skipped for each source.
    func resolve(_ query: UnblockQuery, quality: AudioQuality) async throws -> UnblockStream? {
        // The direct entry point serves prefetch; only the
        // purpose-aware one reports playback logs.
        return try await resolve(query, tokensForDeclared: { Self.tokensForStandardPreference(declared: $0) }, automatic: true, report: false)
    }

    /// The purpose-aware entry point: a manual quality switch honors the
    /// requested tier, while ordinary playback and prefetch use the
    /// lossless-first automatic order on both platforms.
    func resolve(_ query: UnblockQuery, quality: AudioQuality, purpose: UnblockResolver.Purpose) async throws -> UnblockStream? {
        if purpose == .qualitySwitch {
            return try await resolve(query, tokensForDeclared: { Self.tokens(for: quality, declared: $0) }, automatic: false, report: true)
        }
        return try await resolve(query, tokensForDeclared: { Self.tokensForStandardPreference(declared: $0) }, automatic: true, report: purpose == .playback)
    }

    /// The preference-free implementation, used by the entry point above
    /// and by `qualityOptions` (which must enumerate every tier the
    /// source serves, not just the speed-first ones).
    private struct LoadedSource: @unchecked Sendable {
        let id: String
        let name: String
        let managedID: Int?
        let runtime: LXScriptRuntime
        let capabilities: LXScriptRuntime.Capabilities
        let order: Int
    }

    private struct Candidate: @unchecked Sendable {
        let sourceID: String
        let sourceName: String
        let managedID: Int?
        let platform: String
        let token: String
        let runtime: LXScriptRuntime
        let info: [String: Any]
        let failedKey: String
        /// Wave start delay inside the tier race (see `waveDelay`).
        var delay: TimeInterval = 0

        func attempt(reason: String = "", durationMS: Int? = nil) -> PlaybackLogReporter.Attempt {
            .init(sourceName: sourceName, sourceManagedID: managedID,
                  platform: platform, quality: token, reason: reason,
                  durationMS: durationMS)
        }
    }

    private enum CandidateResult: Sendable {
        case live(UnblockStream, Candidate, Int)
        case unreachable(UnblockStream, Candidate, Int)
        case dead(Candidate, String, Int)
        /// Cancelled race branch: not evidence about the source.
        case cancelled
        /// The tier deadline elapsed with candidates still hanging.
        case deadline
    }

    private struct TierOutcome {
        let stream: UnblockStream
        let confirmed: Bool
        let winner: Candidate
        let failures: [(Candidate, String, Int)]
        var winnerMS: Int? = nil
    }

    /// Loads every enabled script in parallel, but only waits
    /// `loadDeadline` for the stragglers: a script whose init hangs
    /// (update check, dead backend) used to hold the first tap for
    /// its full 12s init timeout, because awaiting the store's
    /// unstructured load task ignores cancellation. Loads that miss
    /// the deadline keep running and land in the store cache, so the
    /// next resolve sees them; this resolve races with what is ready.
    private static func loadSources(_ sources: [CustomSource]) async -> [LoadedSource] {
        guard !sources.isEmpty else { return [] }
        let collector = LoadCollector(expected: sources.count)
        return await withCheckedContinuation { continuation in
            collector.attach(continuation)
            for (order, source) in sources.enumerated() {
                Task {
                    let loaded: LoadedSource?
                    if let (runtime, capabilities) = try? await CustomSourceStore.shared.runtime(for: source.id) {
                        loaded = LoadedSource(id: source.id, name: source.name, managedID: source.managedID, runtime: runtime, capabilities: capabilities, order: order)
                    } else {
                        loaded = nil
                    }
                    collector.add(loaded)
                }
            }
            Task {
                try? await Task.sleep(nanoseconds: UInt64(Self.loadDeadline * 1_000_000_000))
                collector.finish()
            }
        }
    }

    /// Collects script loads until all arrive or the deadline fires,
    /// resuming the waiter exactly once. Late arrivals are dropped
    /// here; the store has already cached their runtimes.
    private final class LoadCollector: @unchecked Sendable {
        private let lock = NSLock()
        private var remaining: Int
        private var loaded: [LoadedSource] = []
        private var continuation: CheckedContinuation<[LoadedSource], Never>?
        private var finished = false

        init(expected: Int) { remaining = expected }

        func attach(_ continuation: CheckedContinuation<[LoadedSource], Never>) {
            lock.lock()
            self.continuation = continuation
            lock.unlock()
        }

        func add(_ source: LoadedSource?) {
            lock.lock()
            if let source { loaded.append(source) }
            remaining -= 1
            let done = remaining <= 0
            lock.unlock()
            if done { finish() }
        }

        func finish() {
            lock.lock()
            guard !finished, let continuation else { lock.unlock(); return }
            finished = true
            self.continuation = nil
            let result = loaded.sorted { $0.order < $1.order }
            lock.unlock()
            continuation.resume(returning: result)
        }
    }

    /// One identity lookup: the platform ID found, if any, and
    /// whether the search itself came back empty. The empty mark is
    /// only recorded (`lastEmptyIdentitySearch`) by a caller that
    /// actually needed the fallback — the concurrent prefetch below
    /// must not blame a song whose carried platform then played.
    private struct IdentityLookup: Sendable {
        var found: (platform: String, id: String, durationMS: Int)?
        var searchedEmpty = false
    }

    private static func resolveIdentityIfNeeded(for query: UnblockQuery) async throws -> (platform: String, id: String, durationMS: Int)? {
        guard !hasCarriedID(query) else { return nil }
        let lookup = try await resolveIdentity(for: query)
        if lookup.found == nil, lookup.searchedEmpty {
            Self.lastEmptyIdentitySearch.record(title: query.title)
        }
        return lookup.found
    }

    private static func resolveTier(_ candidates: [Candidate], durationMS: Int, start: Date, rank: Int = 0) async -> (TierOutcome?, [(Candidate, String, Int)]) {
        guard !candidates.isEmpty else { return (nil, []) }
        return await withTaskGroup(of: CandidateResult.self, returning: (TierOutcome?, [(Candidate, String, Int)]).self) { group in
            for candidate in candidates {
                group.addTask {
                    let attemptStart = Date()
                    do {
                        if candidate.delay > 0 {
                            try await Task.sleep(nanoseconds: UInt64(candidate.delay * 1_000_000_000))
                        }
                        let raw = try await Self.withTimeout(Self.candidateTimeout) {
                            try await Self.musicURLWithRetry(runtime: candidate.runtime, platform: candidate.platform, quality: candidate.token, musicInfo: candidate.info, resolveStart: start, allowRetry: candidates.count == 1)
                        }
                        let address = try await Self.resolveAudioUrl(raw)
                        switch try await Self.checkedStream(address, durationMS: durationMS) {
                        case .live(let stream): return .live(stream, candidate, Int(Date().timeIntervalSince(attemptStart) * 1000))
                        case .unreachable(let stream): return .unreachable(stream, candidate, Int(Date().timeIntervalSince(attemptStart) * 1000))
                        case .dead(let reason):
                            Self.failedCache.record(candidate.failedKey)
                            return .dead(candidate, reason, Int(Date().timeIntervalSince(attemptStart) * 1000))
                        }
                    } catch is CancellationError {
                        return .cancelled
                    } catch let error as URLError where error.code == .cancelled {
                        // A losing race branch was cancelled after another
                        // candidate resolved. Do not poison the source cache.
                        return .cancelled
                    } catch {
                        Self.failedCache.record(candidate.failedKey)
                        return .dead(candidate, PlaybackLogReporter.reason(for: error), Int(Date().timeIntervalSince(attemptStart) * 1000))
                    }
                }
            }
            // A tier whose candidates only hang must hand over to the
            // next tier instead of draining until the call timeout:
            // the playable answer is usually one tier down.
            group.addTask {
                try? await Task.sleep(nanoseconds: UInt64(Self.tierDeadline(rank: rank) * 1_000_000_000))
                return .deadline
            }
            var fallback: (UnblockStream, Candidate)?
            var failures: [(Candidate, String, Int)] = []
            var pending = candidates.count
            // Candidates that have not answered yet, by failed-cache
            // key (unique within a bucket). When the deadline cuts
            // the tier, these are the hanging sources: they used to
            // vanish from the playback log entirely, so a dead source
            // that only ever hangs looked like it was never tried.
            var unanswered = Set(candidates.map(\.failedKey))
            for await result in group {
                switch result {
                case .live(let stream, let candidate, let ms):
                    group.cancelAll()
                    let outcome = TierOutcome(stream: stream, confirmed: true, winner: candidate, failures: failures, winnerMS: ms)
                    return (outcome, failures)
                case .unreachable(let stream, let candidate, let ms):
                    if fallback == nil { fallback = (stream, candidate) }
                    unanswered.remove(candidate.failedKey)
                    pending -= 1
                case .dead(let candidate, let reason, let ms):
                    failures.append((candidate, reason, ms))
                    unanswered.remove(candidate.failedKey)
                    pending -= 1
                case .cancelled:
                    pending -= 1
                case .deadline:
                    group.cancelAll()
                    // A cancelled parent also surfaces here (the timer
                    // sleep is `try?`); that is not evidence any
                    // source hung, so record nothing then.
                    let deadlineMS = Int(Self.tierDeadline(rank: rank) * 1000)
                    for candidate in candidates where !Task.isCancelled && unanswered.contains(candidate.failedKey) {
                        Self.failedCache.record(candidate.failedKey)
                        failures.append((candidate, "超时未响应", deadlineMS))
                    }
                    let outcome = fallback.map {
                        TierOutcome(stream: $0.0, confirmed: false, winner: $0.1, failures: failures)
                    }
                    return (outcome, failures)
                }
                // Every candidate answered: do not sit out the rest of
                // the tier deadline waiting for the timer task.
                if pending <= 0 {
                    group.cancelAll()
                    break
                }
            }
            let outcome = fallback.map {
                TierOutcome(stream: $0.0, confirmed: false, winner: $0.1, failures: failures)
            }
            return (outcome, failures)
        }
    }

    private func resolve(_ query: UnblockQuery, tokensForDeclared: ([String]) -> [String], automatic: Bool = true, report: Bool = false) async throws -> UnblockStream? {
        let resolveStart = Date()
        let songKey = Self.identityCacheKey(for: query)
        // A recently resolved address for this song, re-probed before
        // reuse: repeat plays and skip-backs start in one probe
        // instead of a fifteen-source race.
        if automatic, let cached = Self.resolvedCache.get(songKey) {
            if case .live(let stream) = try await Self.checkedStream(cached.address, durationMS: query.durationMS) {
                if report {
                    PlaybackLogReporter.shared.report([PlaybackLogEntry(
                        title: query.title, artist: query.artists.joined(separator: "、"),
                        platform: cached.platform, sourceName: cached.sourceName,
                        sourceManagedID: cached.managedID, result: .success,
                        reason: "", quality: cached.token)])
                }
                return stream
            }
            Self.resolvedCache.remove(songKey)
        }
        let enabled = await CustomSourceStore.shared.enabledSources
        async let loadedTask = Self.loadSources(enabled)
        async let identityTask = Self.resolveIdentityIfNeeded(for: query)
        var resolvedQuery = query
        var probeDurationMS = query.durationMS
        if let found = try await identityTask {
            resolvedQuery.lxPlatform = found.platform
            resolvedQuery.lxPlatformID = found.id
            if found.durationMS > 0 { probeDurationMS = found.durationMS }
        }
        // Cross-platform identity fallback, prefetched concurrently
        // with script loading and phase one (see phase two below).
        // Started here, before awaiting the loads, so even the load
        // window overlaps the search. An unstructured task, not
        // `async let`: when phase one wins, the search is cancelled
        // and abandoned, never awaited — an `async let` scope exit
        // would implicitly await the cancelled search and could hold
        // the winning stream hostage to a script that ignores
        // cancellation.
        let carried = resolvedQuery.lxPlatform
        let identityFallback = carried.map { carried in
            Task { try await Self.resolveIdentity(for: query, excludingPlatform: carried) }
        }
        let loaded = await loadedTask
        var failures: [PlaybackLogReporter.Attempt] = []
        // Playback-log reporting is fire-and-forget and never blocks
        // or fails playback; prefetch/quality-menu resolves skip it.
        func reportOutcome(winner: Candidate?, winnerMS: Int? = nil) {
            guard report else { return }
            var entries = PlaybackLogReporter.entries(
                title: query.title,
                artist: query.artists.joined(separator: "、"),
                winner: winner?.attempt(durationMS: winnerMS), failures: failures)
            let resolveMS = Int(Date().timeIntervalSince(resolveStart) * 1000)
            for index in entries.indices { entries[index].resolveMS = resolveMS }
            if entries.isEmpty {
                entries = [PlaybackLogEntry(
                    title: query.title,
                    artist: query.artists.joined(separator: "、"),
                    platform: "", sourceName: "全部音源", sourceManagedID: nil,
                    result: .fail, reason: "无可用结果", quality: "")]
            }
            PlaybackLogReporter.shared.report(entries)
        }
        func finish(_ outcome: TierOutcome) -> UnblockStream {
            if outcome.confirmed {
                Self.lastWinner.record(sourceID: outcome.winner.sourceID)
                if automatic {
                    Self.resolvedCache.set(songKey, .init(
                        address: outcome.stream.url.absoluteString,
                        platform: outcome.winner.platform, token: outcome.winner.token,
                        sourceName: outcome.winner.sourceName, managedID: outcome.winner.managedID))
                }
            }
            reportOutcome(winner: outcome.winner, winnerMS: outcome.winnerMS)
            return outcome.stream
        }
        // Phase one: the platform the track carries. Server-catalog
        // tracks carry only wy (NetEase) or qs (Qishui), so this is
        // one platform across every source.
        let primary: TierOutcome?
        do {
            primary = try await Self.raceBuckets(
                Self.buildBuckets(query: resolvedQuery, loaded: loaded, songKey: songKey,
                                  tokensForDeclared: tokensForDeclared, automatic: automatic),
                durationMS: probeDurationMS, start: resolveStart, failures: &failures)
        } catch {
            identityFallback?.cancel()
            throw error
        }
        if let primary, primary.confirmed {
            identityFallback?.cancel()
            return finish(primary)
        }
        // Phase two: race the prefetched alternate-platform identity
        // instead of declaring the song unplayable. The pre-server
        // catalog gave tracks QQ/KuGou/Kuwo IDs of their own, so a
        // dead wy backend still left tx/kg/kw chances; server tracks
        // lost those IDs, and qs is served by almost no source. This
        // search used to start only after phase one had burned every
        // tier deadline (8.5s of hanging candidates in the
        // 2026-12-18 logs) and then added its own seconds serially;
        // prefetched alongside phase one, it is usually already
        // answered here.
        var fallbackLookup: IdentityLookup?
        if let identityFallback,
           Date().timeIntervalSince(resolveStart) < Self.resolveTimeBudget {
            fallbackLookup = try await withTaskCancellationHandler {
                try await identityFallback.value
            } onCancel: {
                identityFallback.cancel()
            }
        } else {
            identityFallback?.cancel()
        }
        if let fallbackLookup, fallbackLookup.found == nil, fallbackLookup.searchedEmpty {
            Self.lastEmptyIdentitySearch.record(title: query.title)
        }
        if let found = fallbackLookup?.found {
            var alternate = query
            alternate.lxPlatform = found.platform
            alternate.lxPlatformID = found.id
            // The alternate ID is the only handle the scripts need;
            // stale QQ/KuGou handles from the carried track would
            // shadow it in `carriedID`.
            alternate.qqMid = nil
            alternate.qqMediaMid = nil
            alternate.kugouHash = nil
            alternate.kugouAlbumAudioID = nil
            let alternateDuration = found.durationMS > 0 ? found.durationMS : probeDurationMS
            let outcome = try await Self.raceBuckets(
                Self.buildBuckets(query: alternate, loaded: loaded, songKey: songKey,
                                  tokensForDeclared: tokensForDeclared, automatic: automatic),
                durationMS: alternateDuration, start: resolveStart, failures: &failures)
            if let outcome, outcome.confirmed { return finish(outcome) }
            if primary == nil, let outcome { return finish(outcome) }
        }
        if let primary { return finish(primary) }
        reportOutcome(winner: nil)
        return nil
    }

    /// Candidates grouped by quality rank for one query: every loaded
    /// source x every platform the query carries an ID for. The last
    /// winner races in the first wave regardless of list order.
    private static func buildBuckets(query: UnblockQuery, loaded: [LoadedSource], songKey: String,
                                     tokensForDeclared: ([String]) -> [String], automatic: Bool) -> [[Candidate]] {
        // Prefer ordinary lossless first. Hi-Res is also lossless, but it
        // is usually larger and slower to start; it remains the next tier.
        let automaticOrder = ["flac", "flac24bit", "320k", "128k"]
        let lastWinnerID = lastWinner.sourceID
        var buckets: [[Candidate]] = []
        for source in loaded {
            for platform in Self.platforms(for: query, declared: source.capabilities) {
                let declared = source.capabilities[platform] ?? []
                guard let info = Self.musicInfo(platform: platform, query: query) else { continue }
                let tokens = tokensForDeclared(declared)
                for token in tokens {
                    // Per-tier failure memory: a dead FLAC address must
                    // not skip the same source's playable 320k next time.
                    let failedKey = "\(songKey)||\(source.id)||\(platform)||\(token)"
                    if Self.failedCache.isFailed(failedKey) { continue }
                    let rank: Int
                    if automatic { rank = automaticOrder.firstIndex(of: token) ?? automaticOrder.count }
                    else { rank = tokens.firstIndex(of: token) ?? 0 }
                    while buckets.count <= rank { buckets.append([]) }
                    var candidate = Candidate(sourceID: source.id, sourceName: source.name, managedID: source.managedID, platform: platform, token: token, runtime: source.runtime, info: info, failedKey: failedKey)
                    candidate.delay = min(
                        waveDelay(sourceOrder: source.order, isLastWinner: source.id == lastWinnerID),
                        tierDeadline(rank: rank) / 3)
                    buckets[rank].append(candidate)
                }
            }
        }
        // Order each tier by source health before assigning waves:
        // proven sources (and always the last winner) race in the
        // first wave, chronic failures sink into the second wave
        // instead of occupying first-wave slots on every song. The
        // 2026-12-18 logs had sources failing 6/6, 4/4 and 3/3
        // while the winner answered in under 600ms from wherever
        // the server list had put it. Wave delay is per tier, not
        // per global source order: when the first sources do not
        // declare FLAC, the whole FLAC tier used to wait out the
        // second-wave delay before its first request.
        for rank in buckets.indices {
            let bucket = buckets[rank]
            let scores = bucket.map {
                sourceHealth.score(for: $0.sourceID)
                    + ($0.sourceID == lastWinnerID ? 1000 : 0)
            }
            buckets[rank] = healthOrder(scores: scores).map { bucket[$0] }
            for index in buckets[rank].indices {
                buckets[rank][index].delay = min(
                    waveDelay(sourceOrder: index,
                              isLastWinner: buckets[rank][index].sourceID == lastWinnerID),
                    tierDeadline(rank: rank) / 3)
            }
        }
        return buckets
    }

    /// Races tier buckets in rank order, each bounded by
    /// `tierDeadline`. Returns the first confirmed outcome, else the
    /// first unconfirmed fallback, else nil.
    private static func raceBuckets(_ buckets: [[Candidate]], durationMS: Int, start: Date,
                                    failures: inout [PlaybackLogReporter.Attempt]) async throws -> TierOutcome? {
        var fallback: TierOutcome?
        // Health evidence from this race, recorded once per source
        // per phase: a source failing at three tiers of one song is
        // one bad song for it, not three strikes, and the winner's
        // earlier-tier failure is not counted against its win.
        var failedSourceIDs: Set<String> = []
        func recordHealth(winner: TierOutcome?) {
            var failed = failedSourceIDs
            if let winner {
                if winner.confirmed {
                    sourceHealth.record(sourceID: winner.winner.sourceID, success: true)
                    failed.remove(winner.winner.sourceID)
                } else {
                    // An address whose probe never confirmed is not a
                    // success; count it with the failures.
                    failed.insert(winner.winner.sourceID)
                }
            }
            for sourceID in failed {
                sourceHealth.record(sourceID: sourceID, success: false)
            }
        }
        for (rank, candidates) in buckets.enumerated() {
            guard !candidates.isEmpty else { continue }
            try Task.checkCancellation()
            let (outcome, tierFailures) = await Self.resolveTier(candidates, durationMS: durationMS, start: start, rank: rank)
            failures += tierFailures.map { $0.0.attempt(reason: $0.1, durationMS: $0.2) }
            failedSourceIDs.formUnion(tierFailures.map { $0.0.sourceID })
            if let outcome {
                if outcome.confirmed {
                    recordHealth(winner: outcome)
                    return outcome
                }
                if fallback == nil { fallback = outcome }
            }
            if Date().timeIntervalSince(start) > Self.resolveTimeBudget {
                recordHealth(winner: fallback)
                return fallback
            }
        }
        recordHealth(winner: fallback)
        return fallback
    }

    func qualityOptions(_ query: UnblockQuery) async throws -> [AudioQualityOption] {
        var options: [AudioQualityOption] = []
        for tier: AudioQuality in [.standard, .exhigh, .lossless, .hires] {
            guard let stream = try? await resolve(query, tokensForDeclared: { Self.tokens(for: tier, declared: $0) }, automatic: false, report: false), let served = stream.quality,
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

    /// Automatic playback and prefetch prefer lossless audio. They try
    /// FLAC first, then Hi-Res FLAC, 320k and 128k. A source only gets the
    /// tokens it declares, so unsupported tiers fall through immediately.
    static func tokensForStandardPreference(declared: [String]) -> [String] {
        let preferred = ["flac", "flac24bit", "320k", "128k"].filter(declared.contains)
        return preferred.isEmpty ? tokens(for: .lossless, declared: declared) : preferred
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
    /// The search is capped at `identityTimeout` (or
    /// `identityFallbackTimeout` when excluding a platform that
    /// already failed): a 12-second platform timeout would otherwise
    /// eat the whole budget before the source loop starts. A timed-out
    /// search counts as no identity, not an error. With
    /// `excludingPlatform`, hits on that platform are ignored — the
    /// point is a different platform's ID for the same recording.
    private static func resolveIdentity(for query: UnblockQuery, excludingPlatform: String? = nil) async throws -> IdentityLookup {
        let key = identityCacheKey(for: query) + "|not:" + (excludingPlatform ?? "")
        if let cached = identityCache.get(key) { return IdentityLookup(found: cached) }
        try Task.checkCancellation()
        let timeout = excludingPlatform == nil ? Self.identityTimeout : Self.identityFallbackTimeout
        let hits: [SourcedTrack]
        do {
            hits = try await Self.withTimeout(timeout) {
                let started = Date()
                let keywords = Self.identityKeywords(title: query.title, artists: query.artists)
                let results = await AggregatedSearchService.search(keywords: keywords, limit: 10)
                if !results.isEmpty { return results }
                // An empty answer that arrived fast is likely the shared
                // search backend blinking, not a genuine miss: one retry
                // stays inside the same identity timeout.
                guard Date().timeIntervalSince(started) < Self.identityFastEmptyThreshold else { return results }
                try Task.checkCancellation()
                return await AggregatedSearchService.search(keywords: keywords, limit: 10)
            }
        } catch is CancellationError {
            throw CancellationError()
        } catch {
            return IdentityLookup()
        }
        try Task.checkCancellation()
        let usable = hits.filter { $0.platform != excludingPlatform && !$0.platformSongID.isEmpty }
        // An empty search is the one failure the player can name honestly
        // ("音乐源里没找到这首歌", the same line the explore page shows
        // for an empty result) instead of repeating Qishui's
        // trial-fragment line. A non-empty search that merely fails to
        // match exactly records nothing: that is a different failure.
        // The caller records the empty mark only when it actually
        // falls back to this lookup (see `IdentityLookup`).
        guard let pick = Self.identityPick(hits: usable, title: query.title, artists: query.artists) else {
            return IdentityLookup(searchedEmpty: usable.isEmpty)
        }
        let found = (platform: pick.platform, id: pick.platformSongID, durationMS: pick.durationMS)
        identityCache.set(key, found)
        return IdentityLookup(found: found)
    }

    /// Search keywords for the identity lookup: the cleaned title
    /// core with the first artist first (version markers and
    /// multi-artist strings are what make platform search miss),
    /// then the raw title as a second chance.
    static func identityKeywords(title: String, artists: [String]) -> [String] {
        let core = titleCoreRaw(title)
        // A persisted pre-split track may still carry "A / B" as one
        // artist; search with the first credit only.
        let artist = artists.first?
            .components(separatedBy: " / ").first?
            .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        var keywords: [String] = []
        if !artist.isEmpty { keywords.append("\(core) \(artist)") }
        keywords.append(core)
        if core != title { keywords.append(title) }
        var seen = Set<String>()
        return keywords.filter { !$0.isEmpty && seen.insert($0).inserted }
    }

    /// Whether a search hit's artist string names one of the wanted
    /// artists. Platforms join credits differently ("A / B", "A、B",
    /// "A feat. B"), and the server catalog subtitle is one joined
    /// string, so exact equality rejected genuine matches and left
    /// only the riskier title-only pick.
    static func artistMatches(want: [String], hit: String) -> Bool {
        let hitParts = hit
            .components(separatedBy: CharacterSet(charactersIn: "/、,&"))
            .map { AggregatedSearchService.normalized($0) }
            .filter { !$0.isEmpty }
        let hitWhole = AggregatedSearchService.normalized(hit)
        return want.contains { artist in
            let wanted = AggregatedSearchService.normalized(artist)
            guard !wanted.isEmpty else { return false }
            return hitWhole == wanted || hitParts.contains(wanted)
                || hitWhole.contains(wanted)
        }
    }

    /// Picks the hit for the same recording: exact title core plus a
    /// matching artist first, then exact title core only. Anything
    /// else returns nil — a fuzzy pick would hand the player a
    /// different song under this track's name.
    static func identityPick(hits: [SourcedTrack], title: String, artists: [String]) -> SourcedTrack? {
        let wantTitle = titleCore(title)
        let exactPair = hits.first {
            titleCore($0.title) == wantTitle && artistMatches(want: artists, hit: $0.artist)
        }
        return exactPair ?? hits.first { titleCore($0.title) == wantTitle }
    }

    /// The comparable core of a title: version markers are stripped from
    /// both sides before comparing ("晴天 (Live)" and "晴天" are the same
    /// recording), so a versioned title still matches its plain form. Only
    /// bracketed groups, "feat./ft." tails and a trailing " - Remaster…"
    /// tail are removed; the core itself must still match exactly, so a
    /// different song never matches.
    private static func titleCore(_ raw: String) -> String {
        AggregatedSearchService.normalized(titleCoreRaw(raw))
    }

    /// The title with version markers stripped, still readable:
    /// used as a search keyword, where the normalized form would
    /// lose the word boundaries platform search relies on.
    static func titleCoreRaw(_ raw: String) -> String {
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
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty ? raw : trimmed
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

    private enum TimeoutError: LocalizedError {
        case timedOut

        var errorDescription: String? { "音源请求超时" }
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
        } catch let error as URLError where error.code == .cancelled {
            throw CancellationError()
        } catch {
            guard allowRetry,
                  Date().timeIntervalSince(resolveStart) < Self.resolveTimeBudget else { throw error }
            try await Task.sleep(nanoseconds: UInt64(Self.musicURLRetryDelay * 1_000_000_000))
            try Task.checkCancellation()
            return try await runtime.musicURL(platform: platform, quality: quality, musicInfo: musicInfo)
        }
    }

    /// The source that served the last confirmed stream, persisted
    /// so the next launch still races it in the first wave. Managed
    /// sources keep their local UUID across syncs, so the ID stays
    /// meaningful; a stale ID simply matches nothing.
    private static let lastWinner = LastWinner()

    private final class LastWinner: @unchecked Sendable {
        private let lock = NSLock()
        private var cached: String?

        var sourceID: String? {
            lock.lock()
            defer { lock.unlock() }
            if cached == nil {
                cached = UserDefaults.standard.string(forKey: CustomUnblockSource.lastWinnerDefaultsKey)
            }
            return cached
        }

        func record(sourceID: String) {
            lock.lock()
            cached = sourceID
            lock.unlock()
            UserDefaults.standard.set(sourceID, forKey: CustomUnblockSource.lastWinnerDefaultsKey)
        }
    }

    /// Per-source success/failure counts, persisted so health
    /// ordering survives relaunches (a source dead all week should
    /// not get first-wave slots again just because the app
    /// restarted). Managed sources keep their local UUID across
    /// syncs, so IDs stay meaningful; counts for sources that are
    /// gone simply never match a candidate. Same lock pattern as
    /// `LastWinner`; a corrupt stored value reads as no history.
    private static let sourceHealth = SourceHealthStore()

    // Named Store, not SourceHealth: that name is the probe-verdict
    // enum in SourceHealthCheck.swift, and a nested type would shadow
    // it for the probe code below (build 50225764523).
    private final class SourceHealthStore: @unchecked Sendable {
        private struct Counts: Codable {
            var successes = 0
            var failures = 0
        }

        private let lock = NSLock()
        private var counts: [String: Counts] = [:]
        private var loaded = false

        func score(for sourceID: String) -> Int {
            lock.lock()
            defer { lock.unlock() }
            loadIfNeeded()
            guard let counts = counts[sourceID] else { return 0 }
            return CustomUnblockSource.healthScore(
                successes: counts.successes, failures: counts.failures)
        }

        func record(sourceID: String, success: Bool) {
            lock.lock()
            loadIfNeeded()
            var entry = counts[sourceID] ?? Counts()
            if success {
                entry.successes = min(entry.successes + 1,
                                      CustomUnblockSource.sourceHealthCountCap)
            } else {
                entry.failures = min(entry.failures + 1,
                                     CustomUnblockSource.sourceHealthCountCap)
            }
            counts[sourceID] = entry
            let snapshot = counts
            lock.unlock()
            if let data = try? JSONEncoder().encode(snapshot) {
                UserDefaults.standard.set(
                    data, forKey: CustomUnblockSource.sourceHealthDefaultsKey)
            }
        }

        /// Called with the lock held.
        private func loadIfNeeded() {
            guard !loaded else { return }
            loaded = true
            guard let data = UserDefaults.standard.data(
                    forKey: CustomUnblockSource.sourceHealthDefaultsKey),
                  let stored = try? JSONDecoder().decode(
                    [String: Counts].self, from: data) else { return }
            counts = stored
        }
    }

    /// Recently resolved addresses by song, in memory only: repeat
    /// plays re-probe the address instead of re-racing every source.
    /// Entries expire after `resolvedCacheTTL` and are evicted on a
    /// dead probe, so a stale link never blocks playback.
    private static let resolvedCache = ResolvedCache()

    private final class ResolvedCache: @unchecked Sendable {
        struct Entry {
            let address: String
            let platform: String
            let token: String
            let sourceName: String
            let managedID: Int?
            var storedAt = Date()
        }

        private let lock = NSLock()
        private var entries: [String: Entry] = [:]

        func get(_ key: String) -> Entry? {
            lock.lock()
            defer { lock.unlock() }
            guard let entry = entries[key] else { return nil }
            if Date().timeIntervalSince(entry.storedAt) > CustomUnblockSource.resolvedCacheTTL {
                entries.removeValue(forKey: key)
                return nil
            }
            return entry
        }

        func set(_ key: String, _ entry: Entry) {
            lock.lock()
            if entries.count > 200 {
                let cutoff = Date().addingTimeInterval(-CustomUnblockSource.resolvedCacheTTL)
                entries = entries.filter { $0.value.storedAt > cutoff }
            }
            entries[key] = entry
            lock.unlock()
        }

        func remove(_ key: String) {
            lock.lock()
            entries.removeValue(forKey: key)
            lock.unlock()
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
            // Cap the body: an API endpoint that serves audio directly
            // must not download the whole FLAC just to read its type.
            get.setValue("bytes=0-65535", forHTTPHeaderField: "Range")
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
        case dead(String)
    }

    /// Reads the first bytes of the address to learn its format and size, and
    /// drops previews: a short file over a full-length track reads as a very
    /// low bitrate. Servers that refuse the probe still get to play — unless
    /// they answered 4xx/5xx, which is a definite dead link (see `probe`).
    private static func checkedStream(_ address: String, durationMS: Int) async throws -> StreamCheck {
        guard let url = URL(string: address) else { return .dead("地址无效") }
        let outcome = try await probe(url)
        if case .dead(let status) = outcome {
            // The server answered 4xx/5xx: this address is dead. Return
            // nil so the caller tries the next tier or the next source
            // instead of handing the player a link that can never load.
            return .dead("HTTP \(status)")
        }
        let lower = address.lowercased()
        if lower.contains(".ogg") || lower.contains(".opus") {
            return .dead("地址是 .ogg，iOS 无法播放")
        }
        guard case .live(let probe) = outcome else {
            // No HTTP response at all (network error, timeout, DNS
            // failure): the address may still play, keep the old behavior
            // of returning it as-is.
            return .unreachable(UnblockStream(url: url, quality: nil))
        }
        let seconds = Double(durationMS) / 1000
        let bitrate = AudioQualityOption.estimatedBitrate(byteCount: probe.byteCount, durationSeconds: seconds)
        if let bitrate, bitrate < minimumBitrate { return .dead("试听/占位音频") }
        let served = AudioQualityCheck.flacTier(header: probe.header)
            ?? AudioQualityCheck.lossyTier(bitrate: bitrate.map { $0 * 0.95 })
        let title = served.map {
            AudioQualityOption.unifiedTitle(quality: $0, reportedBitrate: nil,
                                            byteCount: probe.byteCount, durationSeconds: seconds)
        }
        return .live(UnblockStream(url: probe.finalURL ?? url, quality: served, bitrate: bitrate.map { Int($0) }, title: title))
    }

    private struct Probe {
        let header: Data
        let byteCount: Double?
        var finalURL: URL? = nil
    }

    /// What the address probe found. `.dead` is only used when the server
    /// actually answered 4xx/5xx; anything else without a usable response
    /// is `.unreachable`, which the caller treats as "maybe playable".
    private enum ProbeOutcome {
        case unreachable
        case dead(Int)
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
            return (400...599).contains(http.statusCode) ? .dead(http.statusCode) : .unreachable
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
        return .live(Probe(header: header, byteCount: total, finalURL: http.url))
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
