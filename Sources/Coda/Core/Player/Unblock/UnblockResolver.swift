import Foundation
import os.log

/// Finds a full-length stream for a track its own platform will not play:
/// the imun server's managed sources first, then the other platforms
/// (signed-in ones first), with Qishui last. Lookups run in parallel,
/// but the earliest source in that order that succeeds always wins, so
/// the result does not depend on timing. Playback itself goes through
/// `resolveMusicSource` — the server only, no local fallback.
enum UnblockResolver {
    enum Purpose: Hashable {
        case playback
        /// Prefetch skips Qishui, which downloads the whole file up front.
        case prefetch
        /// The player's quality menu picked a tier explicitly: the tier it
        /// was asked for is the tier to serve, not a standing preference.
        case qualitySwitch
    }

    struct Resolution {
        let source: ResolvedAudioSource?
        /// Sources that were tried and failed, plus the one returned.
        let attemptedSources: Set<AudioSourceID>
    }

    /// Above the server resolve's own 10-second cap, so a server
    /// answer near its budget is not cut off by the race around it.
    static let sourceTimeout: TimeInterval = 12
    /// The server-only playback path: the client request itself
    /// caps at `ImunServerAPI.serverResolveTimeout` (14s) and
    /// records 服务器解析超时 when it fires. This bound must sit
    /// above that cap: at 12 it cancelled the request first, so a
    /// server answer landing in the 12-14s window was thrown away
    /// and the timeout reached the player with no recorded reason.
    /// Derived from the request cap so the two cannot drift apart
    /// again. The server's own foreground race budget is 9s, so a
    /// 12-14s answer is network jitter on a finished race, and it
    /// is used, not discarded.
    static let musicSourceTimeout: TimeInterval =
        ImunServerAPI.serverResolveTimeout + 2
    /// Cache-fill resolves run the server's longer background
    /// budget and their request cap is `serverResolveTimeout + 4`
    /// (18s); bounding them at the playback 16s cancelled the
    /// request first and threw away answers landing in the
    /// 16-18s window, so the fill failed and the tap re-resolved
    /// cold. Same +2 margin above that cap.
    static let prefetchMusicSourceTimeout: TimeInterval =
        ImunServerAPI.serverResolveTimeout + 6
    static let totalTimeout: TimeInterval = 15
    /// Qishui runs after the others and needs time to fetch and decrypt.
    static let qishuiTimeout: TimeInterval = 20

    private static let log = Logger(subsystem: "top.anyther.imun", category: "audio-source")
    private static let parallelSources: [any UnblockSource] = [
        CustomUnblockSource(), NeteaseUnblockSource(), QQUnblockSource(), KugouUnblockSource(),
    ]
    private static let lastSource: any UnblockSource = QishuiUnblockSource()

    static func resolve(
        _ track: Track,
        quality: AudioQuality,
        excluding excluded: Set<AudioSourceID> = [],
        purpose: Purpose = .playback
    ) async -> Resolution {
        let query = UnblockQuery(track: track)
        let origin = AudioSourceID(platform: query.origin)
        let usable = parallelSources.filter { $0.id != origin && !excluded.contains($0.id) }
        let ordered = await order(usable)

        var attempted = Set<AudioSourceID>()
        if !ordered.isEmpty {
            let (winner, failed) = await race(ordered, query: query, quality: quality, purpose: purpose)
            attempted.formUnion(failed)
            if let winner {
                attempted.insert(winner.id)
                return Resolution(source: winner, attemptedSources: attempted)
            }
        }

        guard purpose == .playback, lastSource.id != origin, !excluded.contains(lastSource.id),
              !Task.isCancelled, await lastSource.isAvailable()
        else { return Resolution(source: nil, attemptedSources: attempted) }
        attempted.insert(lastSource.id)
        let stream = await attempt(lastSource, query: query, quality: quality, purpose: purpose, timeout: qishuiTimeout)
        return Resolution(source: stream.map { ResolvedAudioSource(id: lastSource.id, url: $0.url, quality: $0.quality, bitrate: $0.bitrate, title: $0.title) },
                          attemptedSources: attempted)
    }

    /// Resolves network audio on the imun server only: its managed
    /// sources race there, and a failure is a failure. Platform APIs
    /// provide catalog data and playlist metadata; they never become
    /// a playback fallback through this entry point, and no source
    /// script is stored or run on-device.
    /// - Parameter bypassesFailureMemory: the listener explicitly
    ///   chose this song (tap, manual next/previous, the play
    ///   button after a failure stop whose toast said 点播放重试).
    ///   A remembered miss must not short-circuit that retry --
    ///   the toast promised a retry, and within the memory's
    ///   minute the tap used to fail instantly with the same
    ///   toast. Automatic advances (failure skip, EOF, repeat-all
    ///   wrap) keep the memory, so a queue of dead songs still
    ///   reaches the streak stop without re-racing every wrap.
    static func resolveMusicSource(
        _ track: Track,
        quality: AudioQuality,
        excluding excluded: Set<AudioSourceID> = [],
        purpose: Purpose = .playback,
        bypassesFailureMemory: Bool = false
    ) async -> Resolution {
        let source = CustomUnblockSource()
        guard !excluded.contains(source.id), !Task.isCancelled else {
            return Resolution(source: nil, attemptedSources: [])
        }
        guard await source.isAvailable() else {
            // No session: the server cannot resolve, and there is no
            // local fallback to try instead. Name it for the toast.
            if purpose == .playback {
                CustomUnblockSource.recordFailure(
                    title: track.name, reason: "请先登录 imun 账号")
            }
            return Resolution(source: nil, attemptedSources: [])
        }
        let attempted: Set<AudioSourceID> = [source.id]
        // The failure memory is per imun account: managed sources
        // differ per account, so one account's miss must not block
        // the next account's first tap on the same song.
        let accountID = await ImunServerAPI.shared.userID
        let stream = await attempt(source, query: UnblockQuery(track: track),
                                   quality: quality, purpose: purpose,
                                   timeout: purpose == .prefetch
                                       ? prefetchMusicSourceTimeout
                                       : musicSourceTimeout,
                                   accountID: accountID,
                                   bypassesFailureMemory: bypassesFailureMemory)
        guard let stream else {
            return Resolution(source: nil, attemptedSources: attempted)
        }
        return Resolution(
            source: ResolvedAudioSource(id: source.id, url: stream.url,
                                        quality: stream.quality,
                                        bitrate: stream.bitrate,
                                        title: stream.title),
            attemptedSources: attempted
        )
    }

    /// The tiers the source serving a gray track offers, for the quality menu.
    static func qualityOptions(for track: Track, source id: AudioSourceID) async -> [AudioQualityOption] {
        guard let source = (parallelSources + [lastSource]).first(where: { $0.id == id }) else { return [] }
        let options = (try? await source.qualityOptions(UnblockQuery(track: track))) ?? []
        return AudioQualityOption.unified(options)
    }

    /// The server source first; then platforms with a saved account
    /// before anonymous ones.
    private static func order(_ sources: [any UnblockSource]) async -> [any UnblockSource] {
        var signedIn: [any UnblockSource] = []
        var anonymous: [any UnblockSource] = []
        for source in sources {
            if source.id.isImported { continue }
            if await source.isSignedIn() { signedIn.append(source) } else { anonymous.append(source) }
        }
        return sources.filter { $0.id.isImported } + signedIn + anonymous
    }

    private enum State { case pending, failed, found(UnblockStream) }
    private enum Event { case finished(Int, UnblockStream?), deadline }

    private static func race(
        _ sources: [any UnblockSource],
        query: UnblockQuery,
        quality: AudioQuality,
        purpose: Purpose
    ) async -> (ResolvedAudioSource?, Set<AudioSourceID>) {
        await withTaskGroup(of: Event.self) { group in
            for (index, source) in sources.enumerated() {
                group.addTask {
                    .finished(index, await attempt(source, query: query, quality: quality, purpose: purpose, timeout: sourceTimeout))
                }
            }
            group.addTask {
                try? await Task.sleep(nanoseconds: UInt64(totalTimeout * 1_000_000_000))
                return .deadline
            }
            defer { group.cancelAll() }

            var states = Array(repeating: State.pending, count: sources.count)
            var failed = Set<AudioSourceID>()
            for await event in group {
                guard case .finished(let index, let stream) = event else { break }
                if let stream { states[index] = .found(stream) } else {
                    states[index] = .failed
                    failed.insert(sources[index].id)
                }
                // The first source in order decides once everything before it failed.
                for (position, state) in states.enumerated() {
                    if case .found(let stream) = state {
                        return (ResolvedAudioSource(id: sources[position].id, url: stream.url,
                                                    quality: stream.quality, bitrate: stream.bitrate,
                                                    title: stream.title), failed)
                    }
                    if case .pending = state { break }
                }
                if !states.contains(where: { if case .pending = $0 { return true }; return false }) { break }
            }
            return (nil, failed)
        }
    }

    /// One source's answer; failures are logged and read as "no stream".
    private static func attempt(
        _ source: any UnblockSource,
        query: UnblockQuery,
        quality: AudioQuality,
        purpose: Purpose,
        timeout: TimeInterval,
        accountID: Int? = nil,
        bypassesFailureMemory: Bool = false
    ) async -> UnblockStream? {
        // Only playback consults or feeds the failure memory. A
        // prefetch miss is speculative (nobody tapped; the tap a
        // minute later must resolve for real, not short-circuit on
        // the prefetch), and a quality-switch miss only says that
        // tier failed — neither may block ordinary playback. The
        // key also carries quality+purpose+account, so even a
        // playback miss at one tier (or under another account)
        // does not block another tier or account. An explicit
        // retry bypasses the consult but still feeds the memory
        // below, so the automatic skip chain after it stays cheap.
        if purpose == .playback, !bypassesFailureMemory,
           let reason = await UnblockFailureMemory.shared.rememberedMiss(
               source.id, query, quality: quality, purpose: purpose,
               accountID: accountID) {
            // The retry short-circuits, but the toast still names
            // why the song failed instead of a generic reason.
            if source.id == .custom {
                CustomUnblockSource.recordFailure(
                    title: query.title, reason: reason ?? "音乐源里没找到这首歌")
            }
            return nil
        }
        do {
            let stream = try await withTimeout(timeout) { try await source.resolve(query, quality: quality, purpose: purpose) }
            if purpose == .playback, !Task.isCancelled {
                if stream == nil {
                    let reason = source.id == .custom
                        ? CustomUnblockSource.peekLastFailureReason(forTitle: query.title)
                        : nil
                    // Only a definitive "no source has this song"
                    // is remembered. A timeout, a dropped network,
                    // an expired login, no sources configured, a
                    // 429 or a server error all return nil here
                    // too, and remembering them made the retry
                    // the toast promised (点播放重试) short-circuit
                    // for a minute with a stale cause -- reconnect
                    // the Wi-Fi, log back in, add a source, and
                    // the tap still failed instantly. Those
                    // resolve for real on the next attempt.
                    if source.id != .custom
                        || CustomUnblockSource.failureIsRememberable(reason) {
                        await UnblockFailureMemory.shared.rememberMiss(
                            source.id, query, quality: quality, purpose: purpose,
                            accountID: accountID, reason: reason)
                    }
                } else {
                    await UnblockFailureMemory.shared.forgetMiss(
                        source.id, query, quality: quality, purpose: purpose,
                        accountID: accountID)
                }
            }
            return stream
        } catch {
            if !Task.isCancelled {
                log.error("source=\(source.id.rawValue, privacy: .public) operation=resolve error=\(error.localizedDescription, privacy: .public)")
                // A timeout here cancelled the source before it
                // could record its own reason; without this the
                // failure toast named no cause. Not remembered as
                // a miss: a timeout is transient and the retry tap
                // (or the next song) must resolve for real.
                if error is TimeoutError, purpose == .playback, source.id == .custom {
                    CustomUnblockSource.recordFailure(
                        title: query.title, reason: "服务器解析超时")
                }
            }
            return nil
        }
    }

    private struct TimeoutError: LocalizedError {
        var errorDescription: String? { "Audio-source lookup timed out" }
    }

    private static func withTimeout<T>(
        _ seconds: TimeInterval,
        _ operation: @escaping @Sendable () async throws -> T?
    ) async throws -> T? {
        try await withThrowingTaskGroup(of: T?.self) { group in
            group.addTask { try await operation() }
            group.addTask {
                try await Task.sleep(nanoseconds: UInt64(seconds * 1_000_000_000))
                throw TimeoutError()
            }
            defer { group.cancelAll() }
            guard let result = try await group.next() else { return nil }
            return result
        }
    }
}

extension UnblockSource {
    /// Sources that do not distinguish purposes resolve the tier they were
    /// asked for; only `CustomUnblockSource` reads the purpose.
    func resolve(_ query: UnblockQuery, quality: AudioQuality, purpose: UnblockResolver.Purpose) async throws -> UnblockStream? {
        try await resolve(query, quality: quality)
    }
}

/// Remembers, for a while, that a source has no copy of a song, so skipping
/// back and forth does not search every platform again. The key carries
/// the quality, purpose and imun account the miss happened at, and the
/// entry keeps the failure reason, so a short-circuited retry can still
/// say why. In-memory only: a relaunch resolves for real.
actor UnblockFailureMemory {
    static let shared = UnblockFailureMemory()
    static let lifetime: TimeInterval = 60

    private struct Key: Hashable {
        let source: AudioSourceID
        let query: UnblockQuery
        let quality: AudioQuality
        let purpose: UnblockResolver.Purpose
        let accountID: Int?
    }

    private struct Entry {
        let expiry: Date
        let reason: String?
    }

    private var misses: [Key: Entry] = [:]

    /// The remembered failure reason (itself optional) when this
    /// exact source+song+quality+purpose missed recently; nil when
    /// there is no live miss and the caller should resolve for real.
    func rememberedMiss(_ source: AudioSourceID, _ query: UnblockQuery,
                        quality: AudioQuality,
                        purpose: UnblockResolver.Purpose,
                        accountID: Int? = nil,
                        now: Date = Date()) -> String?? {
        let key = Key(source: source, query: query, quality: quality,
                      purpose: purpose, accountID: accountID)
        guard let entry = misses[key] else { return nil }
        if entry.expiry > now { return .some(entry.reason) }
        misses[key] = nil
        return nil
    }

    func rememberMiss(_ source: AudioSourceID, _ query: UnblockQuery,
                      quality: AudioQuality,
                      purpose: UnblockResolver.Purpose,
                      accountID: Int? = nil, reason: String?,
                      now: Date = Date()) {
        if misses.count > 500 { misses = misses.filter { $0.value.expiry > now } }
        misses[Key(source: source, query: query, quality: quality,
                   purpose: purpose, accountID: accountID)] =
            Entry(expiry: now.addingTimeInterval(Self.lifetime), reason: reason)
    }

    func forgetMiss(_ source: AudioSourceID, _ query: UnblockQuery,
                    quality: AudioQuality,
                    purpose: UnblockResolver.Purpose,
                    accountID: Int? = nil) {
        misses[Key(source: source, query: query, quality: quality,
                   purpose: purpose, accountID: accountID)] = nil
    }

    func removeAll() {
        misses.removeAll()
    }
}
