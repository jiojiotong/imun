import Foundation

/// One playback attempt through one music source, as reported to the
/// imun server for the admin 播放日志. Names and verdicts only: there
/// is deliberately no field that could carry a playback URL, token,
/// or script body.
struct PlaybackLogEntry: Encodable, Equatable, Sendable {
    enum Result: String, Encodable, Sendable {
        case success
        case fail
    }

    let title: String
    let artist: String
    /// LX platform code the source was asked on (wy/tx/kg/kw/mg/qs).
    let platform: String
    let sourceName: String
    /// Server audio-source ID for managed sources; nil otherwise.
    let sourceManagedID: Int?
    let result: Result
    /// Short failure category ("HTTP 410", "超时", …); empty on success.
    let reason: String
    /// LX quality token tried/served (128k/320k/flac/flac24bit).
    let quality: String
    var durationMS: Int? = nil
    var resolveMS: Int? = nil

    enum CodingKeys: String, CodingKey {
        case title, artist, platform, result, reason, quality
        case sourceName = "source_name"
        case sourceManagedID = "source_managed_id"
        case durationMS = "duration_ms"
        case resolveMS = "resolve_ms"
    }
}

/// Fire-and-forget playback-log reporting. Playback never waits on
/// this: entries are deduplicated, handed to a detached task, and any
/// failure (offline, logged out, server error) is silently dropped.
final class PlaybackLogReporter: @unchecked Sendable {
    static let shared = PlaybackLogReporter()
    /// Same song + source + result inside this window reports once,
    /// so retries and skip-back-and-forth do not flood the log.
    static let dedupeWindow: TimeInterval = 60

    private let lock = NSLock()
    private var lastReported: [String: Date] = [:]
    private let submit: @Sendable ([PlaybackLogEntry]) -> Void

    init(submit: @escaping @Sendable ([PlaybackLogEntry]) -> Void = { entries in
        Task { @MainActor in
            await ImunServerAPI.shared.submitPlaybackLogs(entries)
        }
    }) {
        self.submit = submit
    }

    func report(_ entries: [PlaybackLogEntry], now: Date = Date()) {
        let fresh = entries.filter { entry in
            let key = "\(entry.title)‖\(entry.artist)‖\(entry.sourceName)‖\(entry.result.rawValue)"
            lock.lock()
            defer { lock.unlock() }
            if let last = lastReported[key],
               now.timeIntervalSince(last) < Self.dedupeWindow {
                return false
            }
            lastReported[key] = now
            if lastReported.count > 500 {
                lastReported = lastReported.filter {
                    now.timeIntervalSince($0.value) < Self.dedupeWindow
                }
            }
            return true
        }
        guard !fresh.isEmpty else { return }
        submit(fresh)
    }

    /// One source's attempt outcome inside a single resolve, before
    /// collapsing to log entries.
    struct Attempt: Equatable, Sendable {
        let sourceName: String
        let sourceManagedID: Int?
        let platform: String
        let quality: String
        let reason: String
        var durationMS: Int? = nil
    }

    /// Collapses one resolve's attempts into log entries: the winning
    /// source gets one success entry; every other source that failed
    /// gets one failure entry (its first reason). A source that failed
    /// a higher tier and then served a lower one is only a success —
    /// the log answers "which source played it, which could not".
    static func entries(title: String, artist: String,
                        winner: Attempt?, failures: [Attempt]) -> [PlaybackLogEntry] {
        var result: [PlaybackLogEntry] = []
        if let winner {
            result.append(PlaybackLogEntry(
                title: title, artist: artist, platform: winner.platform,
                sourceName: winner.sourceName,
                sourceManagedID: winner.sourceManagedID,
                result: .success, reason: "", quality: winner.quality, durationMS: winner.durationMS))
        }
        var seen = Set<String>()
        for failure in failures {
            let key = "\(failure.sourceName)‖\(failure.sourceManagedID ?? -1)"
            if let winner,
               failure.sourceName == winner.sourceName,
               failure.sourceManagedID == winner.sourceManagedID {
                continue
            }
            guard seen.insert(key).inserted else { continue }
            result.append(PlaybackLogEntry(
                title: title, artist: artist, platform: failure.platform,
                sourceName: failure.sourceName,
                sourceManagedID: failure.sourceManagedID,
                result: .fail, reason: failure.reason,
                quality: failure.quality, durationMS: failure.durationMS))
        }
        return result
    }

    /// Short failure category for an error thrown while asking a
    /// source for an address. Script errors can embed URLs in their
    /// message; anything URL-shaped is stripped before reporting.
    static func reason(for error: Error) -> String {
        if let urlError = error as? URLError {
            switch urlError.code {
            case .timedOut: return "超时"
            case .notConnectedToInternet, .networkConnectionLost: return "无网络"
            case .cannotFindHost, .dnsLookupFailed: return "域名解析失败"
            case .cancelled: return "已取消"
            default: return "网络错误（\(urlError.code.rawValue)）"
            }
        }
        let message = error.localizedDescription
        if message.localizedCaseInsensitiveContains("timed out")
            || message.localizedCaseInsensitiveContains("timeout") {
            return "超时"
        }
        return sanitize(message)
    }

    /// Strips URL-shaped tokens and caps the length, so a reason can
    /// never smuggle a playback address into the log.
    static func sanitize(_ raw: String) -> String {
        let cleaned = raw
            .components(separatedBy: .whitespacesAndNewlines)
            .filter { !$0.contains("://") }
            .joined(separator: " ")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        if cleaned.isEmpty { return "无结果" }
        return String(cleaned.prefix(120))
    }
}
