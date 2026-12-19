import Foundation

/// Playback resolution through the imun server, and nothing else.
///
/// The LX source scripts live only on the server: the client stores
/// no script, runs no script, and races nothing locally. A tap (or a
/// quality switch, or a cache-fill download) sends the song identity
/// to `POST v1/me/resolve` — next-track warm-up instead goes through
/// `POST v1/me/prefetch`, which logs no play — the server races its
/// managed sources and
/// returns one playable address, or fails — and a failure is a
/// failure, surfaced to the player as an error, never papered over
/// by a local fallback. The server writes the playback log for its
/// own resolve, so the client reports nothing here.
///
/// The type keeps its historical name and `AudioSourceID.custom`
/// identity: cache entries and the quality menu already key off
/// them, and renaming would orphan both for no user-visible gain.
struct CustomUnblockSource: UnblockSource {
    let id = AudioSourceID.custom

    /// Resolution needs the account: the server only resolves for a
    /// signed-in user, whose managed sources it races.
    func isAvailable() async -> Bool {
        await ImunServerAPI.shared.isLoggedIn
    }

    func isSignedIn() async -> Bool {
        await ImunServerAPI.shared.isLoggedIn
    }

    /// The direct entry point serves callers that need an address
    /// (tier probing, cache-fill downloads): it resolves the tier it
    /// was asked for and records no user-facing reason — nobody
    /// tapped anything yet, and the tap that follows resolves again
    /// (a server cache hit when the prefetch landed).
    func resolve(_ query: UnblockQuery, quality: AudioQuality) async throws -> UnblockStream? {
        try await serverStream(query, quality: quality, failurePurpose: nil)
    }

    /// Every purpose resolves the tier it was asked for: playback
    /// passes the user's quality preference, a manual switch names
    /// its tier, and prefetch passes the tier its download wants.
    /// Sending `"auto"` for playback silently ignored the
    /// preference (a standard-quality user still got lossless).
    /// Playback and quality-switch failures record their reason in
    /// separate slots, so a failed switch never becomes the next
    /// playback toast (and vice versa); prefetch records nothing.
    func resolve(_ query: UnblockQuery, quality: AudioQuality, purpose: UnblockResolver.Purpose) async throws -> UnblockStream? {
        switch purpose {
        case .qualitySwitch:
            return try await serverStream(query, quality: quality, failurePurpose: .qualitySwitch)
        case .playback:
            return try await serverStream(query, quality: quality, failurePurpose: .playback)
        case .prefetch:
            // Cache-fill, not a play: the server merges this with
            // any concurrent resolve of the song and logs nothing.
            return try await serverStream(query, quality: quality,
                                          failurePurpose: nil, purpose: "prefetch")
        }
    }

    /// The tiers the quality menu offers for a server-resolved
    /// stream. There is no per-song enumeration to ask for — probing
    /// every tier would run four server resolves and log four
    /// plays — so the menu lists the four LX tiers and the switch
    /// itself resolves on the server, which serves the closest tier
    /// its sources have; the served tier is what the player shows.
    func qualityOptions(_ query: UnblockQuery) async throws -> [AudioQualityOption] {
        [.standard, .exhigh, .lossless, .hires].map {
            AudioQualityOption(quality: $0, title: AudioQualityOption.unifiedTitle(quality: $0))
        }
    }

    /// One server resolve, reduced to "a stream, or nil": logged
    /// out, a 404 (every source failed server-side), a timeout, or
    /// any network/server error all return nil and the player shows
    /// the recorded reason. Cancellation is the one outcome that
    /// throws — a skip cancels the request and must not be read as
    /// a failure of the next song.
    private func serverStream(_ query: UnblockQuery, quality: AudioQuality?,
                              failurePurpose: UnblockResolver.Purpose?,
                              purpose: String? = nil) async throws -> UnblockStream? {
        do {
            let result = try await ImunServerAPI.shared.resolveOnServer(
                query, quality: quality, purpose: purpose)
            guard let stream = result.stream else {
                if let failurePurpose {
                    Self.lastFailure.record(title: query.title, reason: "服务器返回的播放地址无效",
                                            purpose: failurePurpose)
                }
                return nil
            }
            return stream
        } catch is CancellationError {
            throw CancellationError()
        } catch let error as URLError where error.code == .cancelled {
            if Task.isCancelled { throw CancellationError() }
            if let failurePurpose {
                Self.lastFailure.record(title: query.title, reason: Self.failureMessage(for: error),
                                        purpose: failurePurpose)
            }
            return nil
        } catch {
            if Task.isCancelled { throw CancellationError() }
            if let failurePurpose {
                Self.lastFailure.record(title: query.title, reason: Self.failureMessage(for: error),
                                        purpose: failurePurpose)
            }
            return nil
        }
    }

    /// The user-facing reason for a failed server resolve. Server
    /// detail strings are already written for the user ("没有可用的
    /// 音源", "请先登录 imun 账号"); transport errors are reduced to
    /// a short category so a raw URLSession message never reaches
    /// the toast.
    static func failureMessage(for error: Error) -> String {
        if let apiError = error as? ImunAPIError {
            switch apiError {
            case .unauthorized:
                return "请先登录 imun 账号"
            case .serverStatus(let status, let message):
                // A 404's detail says which failure it was — no
                // sources configured ("没有可用的音源"), every
                // source failed ("全部音源都没有返回可播地址"), or
                // the song was not found — so pass it through
                // verbatim instead of flattening all three into
                // "没找到". Only the synthetic fallback the API
                // layer invents when the body carried no detail
                // reads as the generic not-found.
                let detail = message.trimmingCharacters(in: .whitespacesAndNewlines)
                if status == 404, detail.isEmpty || detail.hasPrefix("请求失败（") {
                    return "音乐源里没找到这首歌"
                }
                return detail.isEmpty ? "服务器解析失败" : detail
            case .server(let message):
                // send() reduces a transport timeout to this
                // generic wording; the resolve toast names the
                // layer that timed out, matching the resolver's
                // own bound, instead of two wordings for one
                // failure depending on which cap fired first.
                return message == "请求超时，请稍后重试"
                    ? "服务器解析超时" : message
            case .invalidServerURL:
                return "imun 服务地址无效"
            case .keychain, .decoding:
                return "服务器解析失败"
            }
        }
        if let urlError = error as? URLError {
            switch urlError.code {
            case .timedOut:
                return "服务器解析超时"
            case .notConnectedToInternet, .networkConnectionLost:
                return "无网络，服务器解析失败"
            default:
                return "服务器解析失败"
            }
        }
        return "服务器解析失败"
    }

    /// Whether a recorded failure may feed the 60-second failure
    /// memory: only the server's definitive "every source was
    /// asked and none has this song" answers. Everything else --
    /// timeout, no network, expired login, no sources configured
    /// yet, rate limit, server error, an unusable address -- is a
    /// state the listener or an admin can change inside that
    /// minute, and remembering it short-circuited the retry the
    /// failure toast promised, with the stale cause.
    static func failureIsRememberable(_ reason: String?) -> Bool {
        reason == "全部音源都没有返回可播地址"
            || reason == "音乐源里没找到这首歌"
    }

    /// The most recent resolve failure per purpose, for the
    /// player's toasts: the title it belongs to and the reason.
    /// One slot per purpose behind a lock, so a quality-switch
    /// failure cannot be read back as a playback failure (or the
    /// reverse); `take` clears its slot and only answers for the
    /// matching title, so a stale failure can never be blamed on
    /// the next song.
    private static let lastFailure = LastFailure()

    static func takeLastFailureReason(forTitle title: String,
                                      purpose: UnblockResolver.Purpose = .playback) -> String? {
        lastFailure.take(title: title, purpose: purpose)
    }

    /// The recorded reason without consuming it: the failure
    /// memory stores it alongside the miss, so a retry that
    /// short-circuits on the memory can still toast why.
    static func peekLastFailureReason(forTitle title: String,
                                      purpose: UnblockResolver.Purpose = .playback) -> String? {
        lastFailure.peek(title: title, purpose: purpose)
    }

    /// Records a failure that never reached the server (the
    /// resolver's availability gate), for the same toast.
    static func recordFailure(title: String, reason: String,
                              purpose: UnblockResolver.Purpose = .playback) {
        lastFailure.record(title: title, reason: reason, purpose: purpose)
    }

    private final class LastFailure: @unchecked Sendable {
        private let lock = NSLock()
        private var entries: [UnblockResolver.Purpose: (title: String, reason: String)] = [:]

        func record(title: String, reason: String, purpose: UnblockResolver.Purpose) {
            lock.lock()
            defer { lock.unlock() }
            entries[purpose] = (title, reason)
        }

        func peek(title: String, purpose: UnblockResolver.Purpose) -> String? {
            lock.lock()
            defer { lock.unlock() }
            guard let entry = entries[purpose], entry.title == title else { return nil }
            return entry.reason
        }

        func take(title: String, purpose: UnblockResolver.Purpose) -> String? {
            lock.lock()
            defer { lock.unlock() }
            guard let entry = entries[purpose], entry.title == title else { return nil }
            entries[purpose] = nil
            return entry.reason
        }
    }

    /// Removes what the old local-source design left on disk: the
    /// synced/imported scripts under `CustomSources/` and the local
    /// race's identity/health/winner caches. The client stores no
    /// source scripts anymore, including ones an older build synced.
    /// Idempotent and cheap; called at bootstrap.
    static func purgeLegacyLocalSources() {
        let support = FileManager.default.urls(
            for: .applicationSupportDirectory, in: .userDomainMask).first
        if let support {
            let directory = support
                .appendingPathComponent(CodaIdentity.namespace, isDirectory: true)
                .appendingPathComponent("CustomSources", isDirectory: true)
            try? FileManager.default.removeItem(at: directory)
        }
        for key in ["imun.identityCache", "imun.lastWinningSourceID", "imun.sourceHealth"] {
            UserDefaults.standard.removeObject(forKey: key)
        }
    }
}
