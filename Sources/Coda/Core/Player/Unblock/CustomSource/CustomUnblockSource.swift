import Foundation

/// Playback resolution through the imun server, and nothing else.
///
/// The LX source scripts live only on the server: the client stores
/// no script, runs no script, and races nothing locally. A tap (or a
/// prefetch, or a quality switch) sends the song identity to
/// `POST v1/me/resolve`; the server races its managed sources and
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

    /// The direct entry point serves prefetch: automatic quality
    /// order, and a failure records no user-facing reason — nobody
    /// tapped anything yet, and the tap that follows resolves again
    /// (a server cache hit when the prefetch landed).
    func resolve(_ query: UnblockQuery, quality: AudioQuality) async throws -> UnblockStream? {
        try await serverStream(query, quality: nil, recordFailure: false)
    }

    /// A manual quality switch names its tier; ordinary playback and
    /// prefetch take the server's automatic (lossless-first) order.
    /// Only playback records the failure reason the player toasts.
    func resolve(_ query: UnblockQuery, quality: AudioQuality, purpose: UnblockResolver.Purpose) async throws -> UnblockStream? {
        switch purpose {
        case .qualitySwitch:
            return try await serverStream(query, quality: quality, recordFailure: false)
        case .playback:
            return try await serverStream(query, quality: nil, recordFailure: true)
        case .prefetch:
            return try await serverStream(query, quality: nil, recordFailure: false)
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
                              recordFailure: Bool) async throws -> UnblockStream? {
        do {
            let result = try await ImunServerAPI.shared.resolveOnServer(query, quality: quality)
            guard let stream = result.stream else {
                if recordFailure {
                    Self.lastFailure.record(title: query.title, reason: "服务器返回的播放地址无效")
                }
                return nil
            }
            return stream
        } catch is CancellationError {
            throw CancellationError()
        } catch let error as URLError where error.code == .cancelled {
            if Task.isCancelled { throw CancellationError() }
            if recordFailure {
                Self.lastFailure.record(title: query.title, reason: Self.failureMessage(for: error))
            }
            return nil
        } catch {
            if Task.isCancelled { throw CancellationError() }
            if recordFailure {
                Self.lastFailure.record(title: query.title, reason: Self.failureMessage(for: error))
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
                return status == 404 ? "音乐源里没找到这首歌" : message
            case .server(let message):
                return message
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

    /// The most recent playback resolve failure, for the player's
    /// unplayable toast: the title it belongs to and the reason.
    /// A single slot behind a lock; `take` clears it and only
    /// answers for the matching title, so a stale failure can never
    /// be blamed on the next song.
    private static let lastFailure = LastFailure()

    static func takeLastFailureReason(forTitle title: String) -> String? {
        lastFailure.take(title: title)
    }

    /// Records a failure that never reached the server (the
    /// resolver's availability gate), for the same toast.
    static func recordFailure(title: String, reason: String) {
        lastFailure.record(title: title, reason: reason)
    }

    private final class LastFailure: @unchecked Sendable {
        private let lock = NSLock()
        private var entry: (title: String, reason: String)?

        func record(title: String, reason: String) {
            lock.lock()
            defer { lock.unlock() }
            entry = (title, reason)
        }

        func take(title: String) -> String? {
            lock.lock()
            defer { lock.unlock() }
            guard let entry, entry.title == title else { return nil }
            self.entry = nil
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
