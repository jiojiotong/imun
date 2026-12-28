// imun server API: catalog, account, and server-side source resolution.
import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif
#if canImport(Combine)
import Combine
#endif

struct ImunCatalogItem: Codable, Hashable, Identifiable, Sendable {
    let id: String
    let provider: String
    let kind: String
    let title: String
    let subtitle: String
    let coverURL: String
    let durationMS: Int?
    let trackCount: Int
    let playCount: Int
    let metadata: [String: String]

    var key: String { "\(provider)/\(kind)/\(id)" }
    var platformName: String {
        switch provider {
        case "qishui": return "汽水音乐"
        case "qq": return "QQ音乐"
        case "kugou": return "酷狗音乐"
        case "bodian": return "波点音乐"
        default: return "网易云"
        }
    }

    enum CodingKeys: String, CodingKey {
        case id, provider, kind, title, subtitle, metadata
        case coverURL = "cover_url", durationMS = "duration_ms"
        case trackCount = "track_count", playCount = "play_count"
    }
}

struct ImunCatalogDetail: Decodable, Sendable {
    let id: String
    let provider: String
    let kind: String
    let title: String
    let subtitle: String
    let coverURL: String
    let trackCount: Int
    let items: [ImunCatalogItem]
    enum CodingKeys: String, CodingKey {
        case id, provider, kind, title, subtitle, items
        case coverURL = "cover_url", trackCount = "track_count"
    }
}

struct ImunFavorite: Decodable, Hashable, Identifiable, Sendable {
    let id: Int
    let kind: String
    let provider: String
    let remoteID: String
    let title: String
    let subtitle: String
    let coverURL: String
    let payload: [String: String]
    var key: String { "\(provider)/\(kind)/\(remoteID)" }
    var item: ImunCatalogItem {
        .init(id: remoteID, provider: provider, kind: kind, title: title,
              subtitle: subtitle, coverURL: coverURL, durationMS: payload["duration_ms"].flatMap { Int($0) },
              trackCount: Int(payload["track_count"] ?? "") ?? 0,
              playCount: Int(payload["play_count"] ?? "") ?? 0, metadata: payload)
    }
    enum CodingKeys: String, CodingKey {
        case id, kind, provider, title, subtitle, payload
        case remoteID = "remote_id", coverURL = "cover_url"
    }
}

/// LX quality tokens on the wire for `POST v1/me/resolve`, mapped to
/// and from the player's `AudioQuality` tiers. A manual quality
/// switch names the tier it wants, and the server picks the closest
/// token its sources declare. `nil` quality is the automatic
/// (lossless-first) order, sent as `"auto"`.
enum ImunResolveQuality {
    static func token(for quality: AudioQuality?) -> String {
        switch quality {
        case nil: return "auto"
        case .standard: return "128k"
        case .higher, .exhigh: return "320k"
        case .lossless: return "flac"
        case .hires, .jyeffect, .sky, .jymaster: return "flac24bit"
        }
    }

    /// The tier a served token reads as in the player; an unknown or
    /// `"auto"` token has no tier to show.
    static func audioQuality(forToken token: String?) -> AudioQuality? {
        switch token {
        case "128k": return .standard
        case "320k": return .exhigh
        case "flac": return .lossless
        case "flac24bit": return .hires
        default: return nil
        }
    }
}

/// One `POST v1/me/resolve` body: the song identity plus every
/// platform handle the track already carries, so the server can ask
/// its managed sources directly instead of searching. Optional
/// handles encode as explicit `null`, matching the contract.
struct ImunResolveRequest: Encodable, Equatable, Sendable {
    let title: String
    let artists: [String]
    let album: String
    let durationMS: Int
    /// LX platform code (wy/qs/tx/kg/kw/mg), or nil when the track
    /// carries no platform the server can be asked on.
    let platform: String?
    let platformID: String?
    let qqMid: String?
    let qqMediaMid: String?
    let kugouHash: String?
    let kugouAlbumAudioID: String?
    /// `"auto"`, or one LX token for a manual quality switch.
    let quality: String
    /// `"prefetch"` when a cache-fill download asks for the address:
    /// the server runs the same race (merged with any concurrent
    /// playback resolve of the song) but writes no playback log.
    /// Nil for playback, so the field is omitted.
    let purpose: String?

    /// Truncate by unicode scalars, the way the server counts
    /// length, so a grapheme-heavy title cannot pass here and
    /// diverge from the server's own truncation there.
    private static func capped(_ value: String, _ limit: Int) -> String {
        String(String.UnicodeScalarView(Array(value.unicodeScalars.prefix(limit))))
    }

    init(query: UnblockQuery, quality: AudioQuality?, purpose: String? = nil) {
        self.purpose = purpose
        // Clamped to the server's request limits: a 422 would only
        // waste the round trip on a request that cannot succeed.
        // Title/album/handles were not clamped, so a track with a
        // >512-scalar catalog title (long classical movements)
        // failed every resolve and poisoned its prefetch batch.
        title = Self.capped(query.title, 512)
        artists = Array(query.artists.filter { !$0.isEmpty }
            .prefix(16).map { Self.capped($0, 512) })
        album = Self.capped(query.album, 512)
        durationMS = min(max(0, query.durationMS), 3_600_000)
        let carried = Self.carriedPlatform(for: query)
        platform = carried.platform
        platformID = carried.id.map { Self.capped($0, 256) }
        qqMid = Self.nonEmpty(query.qqMid).map { Self.capped($0, 256) }
        qqMediaMid = Self.nonEmpty(query.qqMediaMid).map { Self.capped($0, 256) }
        kugouHash = Self.nonEmpty(query.kugouHash).map { Self.capped($0, 256) }
        kugouAlbumAudioID = Self.nonEmpty(query.kugouAlbumAudioID)
            .map { Self.capped($0, 256) }
        self.quality = ImunResolveQuality.token(for: quality)
    }

    /// The platform + song ID to ask on: the LX identity the track
    /// carries from catalog/search first (that is the ID the scripts
    /// take), else the track's own platform with whichever of its
    /// handles doubles as the song ID (QQ mid, KuGou hash). NetEase
    /// and Qishui catalog tracks carry their ID as the LX identity,
    /// so a bare origin there sends no ID and the server searches by
    /// title/artists instead.
    static func carriedPlatform(for query: UnblockQuery) -> (platform: String?, id: String?) {
        let known = ["wy", "qs", "tx", "kg", "kw", "mg"]
        if let lx = query.lxPlatform, known.contains(lx),
           let id = nonEmpty(query.lxPlatformID) {
            return (lx, id)
        }
        switch query.origin {
        case .netease: return ("wy", nil)
        case .qq: return ("tx", nonEmpty(query.qqMid))
        case .kugou: return ("kg", nonEmpty(query.kugouHash))
        case .qishui: return ("qs", nil)
        case .bodian: return ("kw", nil)
        }
    }

    private static func nonEmpty(_ value: String?) -> String? {
        guard let value else { return nil }
        let trimmed = value.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty ? nil : trimmed
    }

    enum CodingKeys: String, CodingKey {
        case title, artists, album, platform, quality, purpose
        case durationMS = "duration_ms"
        case platformID = "platform_id"
        case qqMid = "qq_mid"
        case qqMediaMid = "qq_media_mid"
        case kugouHash = "kugou_hash"
        case kugouAlbumAudioID = "kugou_album_audio_id"
    }

    func encode(to encoder: Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(title, forKey: .title)
        try container.encode(artists, forKey: .artists)
        try container.encode(album, forKey: .album)
        try container.encode(durationMS, forKey: .durationMS)
        // The contract spells absent handles as null, not omitted.
        try container.encode(platform, forKey: .platform)
        try container.encode(platformID, forKey: .platformID)
        try container.encode(qqMid, forKey: .qqMid)
        try container.encode(qqMediaMid, forKey: .qqMediaMid)
        try container.encode(kugouHash, forKey: .kugouHash)
        try container.encode(kugouAlbumAudioID, forKey: .kugouAlbumAudioID)
        try container.encode(quality, forKey: .quality)
        try container.encodeIfPresent(purpose, forKey: .purpose)
    }
}

/// Lenient field reads for the resolve response: only `url` decides
/// whether the answer is usable, so a field arriving in an unexpected
/// shape (an ID as a number, a missing attempt reason) must not fail
/// the whole decode and throw away a playable address.
private enum ImunFlexibleDecode {
    static func string<K: CodingKey>(_ container: KeyedDecodingContainer<K>, _ key: K) -> String? {
        if let value = try? container.decodeIfPresent(String.self, forKey: key),
           !value.isEmpty {
            return value
        }
        if let value = try? container.decodeIfPresent(Int.self, forKey: key) {
            return String(value)
        }
        return nil
    }

    static func int<K: CodingKey>(_ container: KeyedDecodingContainer<K>, _ key: K) -> Int? {
        if let value = try? container.decodeIfPresent(Int.self, forKey: key) {
            return value
        }
        if let value = try? container.decodeIfPresent(Double.self, forKey: key),
           value.isFinite {
            return Int(value.rounded())
        }
        if let value = try? container.decodeIfPresent(String.self, forKey: key) {
            return Int(value)
        }
        return nil
    }
}

/// One source attempt inside a server resolve, as the server reports
/// it. Diagnostic only on the client: the server has already written
/// the playback log for the whole resolve.
struct ImunResolveAttempt: Decodable, Equatable, Sendable {
    let sourceName: String?
    let sourceID: String?
    let platform: String?
    let quality: String?
    let result: String?
    let reason: String?
    let durationMS: Int?

    enum CodingKeys: String, CodingKey {
        case platform, quality, result, reason
        case sourceName = "source_name"
        case sourceID = "source_id"
        case durationMS = "duration_ms"
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        sourceName = ImunFlexibleDecode.string(container, .sourceName)
        sourceID = ImunFlexibleDecode.string(container, .sourceID)
        platform = ImunFlexibleDecode.string(container, .platform)
        quality = ImunFlexibleDecode.string(container, .quality)
        result = ImunFlexibleDecode.string(container, .result)
        reason = ImunFlexibleDecode.string(container, .reason)
        durationMS = ImunFlexibleDecode.int(container, .durationMS)
    }
}

/// A successful `POST v1/me/resolve` answer: one playable address,
/// the source that served it, and the attempts behind it.
struct ImunResolveResult: Decodable, Equatable, Sendable {
    let url: String
    let sourceName: String?
    let sourceID: String?
    let platform: String?
    let quality: String?
    let resolveMS: Int?
    let attempts: [ImunResolveAttempt]

    enum CodingKeys: String, CodingKey {
        case url, platform, quality, attempts
        case sourceName = "source_name"
        case sourceID = "source_id"
        case resolveMS = "resolve_ms"
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        guard let address = ImunFlexibleDecode.string(container, .url) else {
            throw DecodingError.dataCorruptedError(
                forKey: .url, in: container,
                debugDescription: "resolve response has no url")
        }
        url = address
        sourceName = ImunFlexibleDecode.string(container, .sourceName)
        sourceID = ImunFlexibleDecode.string(container, .sourceID)
        platform = ImunFlexibleDecode.string(container, .platform)
        quality = ImunFlexibleDecode.string(container, .quality)
        resolveMS = ImunFlexibleDecode.int(container, .resolveMS)
        attempts = (try? container.decodeIfPresent(
            [ImunResolveAttempt].self, forKey: .attempts)) ?? []
    }

    /// The stream to hand the player, or nil when the address is not
    /// an http(s) URL — the caller then reports the failure instead
    /// of handing AVFoundation something it cannot load.
    var stream: UnblockStream? {
        guard let address = URL(string: url),
              let scheme = address.scheme?.lowercased(),
              scheme == "http" || scheme == "https",
              address.host != nil else { return nil }
        let served = ImunResolveQuality.audioQuality(forToken: quality)
        return UnblockStream(
            url: address, quality: served, bitrate: nil,
            title: served.map { AudioQualityOption.unifiedTitle(quality: $0) })
    }
}

private struct ImunFavoriteCreate: Encodable {
    let provider: String
    let kind: String
    let remoteID: String
    let title: String
    let subtitle: String
    let coverURL: String
    let metadata: [String: String]

    /// Metadata keys the client itself writes and reads back (see
    /// `ImunCatalogItem.from`/`track()`). Anything else riding along
    /// in a catalog item -- upstream extras, stale handles -- is
    /// dropped instead of being persisted into the favorite.
    private static let allowedMetadataKeys: Set<String> = [
        "album", "artist", "artists", "album_id", "artist_id",
        "qq_mid", "qq_media_mid", "kugou_hash", "kugou_album_audio_id",
        "bodian_music_id", "duration_ms", "track_count", "play_count",
    ]

    /// Truncate by unicode scalars, the way the server counts
    /// length, so a grapheme-heavy title cannot pass here and 422
    /// there.
    private static func capped(_ value: String, _ limit: Int) -> String {
        String(String.UnicodeScalarView(Array(value.unicodeScalars.prefix(limit))))
    }

    /// Client-side precheck mirroring the server's bounds: a favorite
    /// that cannot be stored (empty title/remote ID, an album/artist
    /// from a provider whose detail pages the client cannot open)
    /// fails here with a readable reason instead of a server 422.
    init?(_ item: ImunCatalogItem) {
        let providers = ["netease", "qishui", "qq", "kugou", "bodian"]
        let kinds = ["song", "playlist", "radio", "album", "artist"]
        // The id the server will store: internal whitespace /
        // format characters stripped and numeric variants
        // normalized there, so sending the raw spelling made
        // the response check report a stored favorite as a
        // failure (and a format-only id passed here, then 422'd).
        let remoteID = ImunServerAPI.normalizedRemoteID(
            provider: item.provider, id: item.id)
        let title = item.title.trimmingCharacters(in: .whitespacesAndNewlines)
        guard providers.contains(item.provider), kinds.contains(item.kind),
              !remoteID.isEmpty, remoteID.unicodeScalars.count <= 256
        else { return nil }
        // Only songs favorite from QQ/KuGou/Bodian: playlist, radio,
        // album and artist favorites only open for NetEase/Qishui
        // (the detail route), and the server rejects the rest.
        // The precheck used to block only album/artist, so a QQ
        // playlist/radio favorite passed here and 422'd there.
        if item.kind != "song" {
            guard item.provider == "netease" || item.provider == "qishui" else { return nil }
        }
        provider = item.provider
        kind = item.kind
        self.remoteID = remoteID
        // An empty title stores as the server's own fallback,
        // like playlist songs; refusing here made such a song
        // unfavoritable while it saved into a playlist fine.
        self.title = Self.capped(title.isEmpty ? "未知标题" : title, 512)
        subtitle = Self.capped(item.subtitle.trimmingCharacters(in: .whitespacesAndNewlines), 1024)
        let cover = item.coverURL.trimmingCharacters(in: .whitespacesAndNewlines)
        coverURL = (cover.hasPrefix("https://") || cover.hasPrefix("http://"))
            ? Self.capped(cover, 2048) : ""
        var values: [String: String] = [:]
        for (key, value) in item.metadata where Self.allowedMetadataKeys.contains(key) {
            let cleaned = value.trimmingCharacters(in: .whitespacesAndNewlines)
            if !cleaned.isEmpty { values[key] = Self.capped(cleaned, 1024) }
        }
        if let duration = item.durationMS, duration > 0 { values["duration_ms"] = String(duration) }
        if item.trackCount > 0 { values["track_count"] = String(item.trackCount) }
        if item.playCount > 0 { values["play_count"] = String(item.playCount) }
        metadata = values
    }
    enum CodingKeys: String, CodingKey {
        case provider, kind, title, subtitle, metadata
        case remoteID = "remote_id", coverURL = "cover_url"
    }
}

struct ImunSongPage: Sendable {
    let items: [ImunCatalogItem]
    let hasMore: Bool
    let unavailable: [String]
}

private struct ImunTokenResponse: Decodable {
    let accessToken: String
    let expiresIn: Int
    let userID: Int
    // Profile fields ride along so the library page shows the
    // name/avatar without a second request; optional because an
    // older server does not send them.
    let displayName: String?
    let hasAvatar: Bool?
    let avatarVersion: Int?
    enum CodingKeys: String, CodingKey {
        case accessToken = "access_token", expiresIn = "expires_in", userID = "user_id"
        case displayName = "display_name", hasAvatar = "has_avatar"
        case avatarVersion = "avatar_version"
    }
}

struct ImunProfile: Decodable, Sendable {
    // Optional only because an older server may not send it;
    // when present it must name the signed-in account (see
    // applyProfile).
    let userID: Int?
    let displayName: String
    let hasAvatar: Bool
    let avatarVersion: Int
    enum CodingKeys: String, CodingKey {
        case userID = "user_id"
        case displayName = "display_name", hasAvatar = "has_avatar"
        case avatarVersion = "avatar_version"
    }
}

private struct ImunSession: Codable {
    let email: String
    let userID: Int
    let token: String
    let expiry: Date
    var origin: String
    // Optional so sessions saved before profiles existed decode.
    var displayName: String? = nil
    var avatarVersion: Int? = nil
    // Presence is its own fact: avatarVersion is a change
    // counter that also moves on delete, so version > 0 no
    // longer means an avatar is stored. Nil on old sessions
    // (derive from the version, the old rule).
    var hasAvatar: Bool? = nil
}

/// A logout revocation that has not reached the server yet. The
/// fire-and-forget revoke used to die with the app (kill, crash,
/// tunnel): the local session was gone but the copied token stayed
/// valid server-side for its whole lifetime. Pending records
/// ride in the Keychain next to the session and are re-sent on
/// the next launch until the server acknowledges each one. A
/// queue, not a single record: logging out account A offline,
/// signing in as B and logging out again used to overwrite A's
/// undelivered revocation, leaving A's token valid server-side
/// for its whole lifetime.
private struct ImunPendingRevocation: Codable {
    let token: String
    let expiry: Date
    let origin: String
}

enum ImunAPIError: LocalizedError {
    case invalidServerURL, unauthorized, keychain, server(String), serverStatus(Int, String), decoding
    var errorDescription: String? {
        switch self {
        case .invalidServerURL: return "imun 服务地址无效"
        case .unauthorized: return "请先登录 imun 账号"
        case .keychain: return "无法将登录状态保存至钥匙串"
        case .server(let message): return message
        case .serverStatus(_, let message): return message
        case .decoding: return "无法读取 imun 返回的数据"
        }
    }
}

private final class ImunRedirectPolicy: NSObject, URLSessionTaskDelegate, @unchecked Sendable {
    func urlSession(_ session: URLSession, task: URLSessionTask,
                    willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest,
                    completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }
}

@MainActor
final class ImunServerAPI: ObservableObject {
    static let shared = ImunServerAPI()
    // iOS has a single account authority. A missing URL must report a configuration
    // error when connecting, never expose a provider login instead.
    #if os(iOS) || os(tvOS)
    nonisolated static let isConfigured = true
    #else
    nonisolated static let isConfigured = Bundle.main.object(forInfoDictionaryKey: "IMUN_SERVER_URL") != nil
    #endif
    private static let sessionKey = "imun.session.v1"
    private static let pendingRevocationKey = "imun.pendingRevocation.v1"
    private var revocationInFlight = false
    private let baseURL: URL?
    private let network: URLSession
    @Published private var loginState: ImunSession?
    @Published private(set) var tokenRevision = UUID()
    private var loginAttempt = UUID()
    private var refreshInFlight = false
    /// Last platform-degraded notice shown per platform, so a
    /// degraded platform toasts once instead of on every request.
    private var degradedNotice: [String: Date] = [:]
    /// Server catalog budget (shelf/modes/detail) is 18s and the
    /// feed budget (radio/mode) 25s; client caps sit five seconds
    /// past them for the response trip.
    nonisolated static let catalogTimeout: TimeInterval = 23
    nonisolated static let feedTimeout: TimeInterval = 30
    private var lastRefreshAttempt: Date?
    /// In-memory catalog cache: home/search/playlist views used to
    /// refetch everything on every appearance (4 requests, 0 hits).
    private var catalogCache: [String: (Date, Any)] = [:]
    private func cached<T>(_ key: String, ttl: TimeInterval) -> T? {
        // Negative age (clock moved back) is not freshness: it
        // kept the entry "inside TTL" until wall time caught up.
        guard let hit = catalogCache[key] else { return nil }
        let age = Date().timeIntervalSince(hit.0)
        guard age >= 0, age < ttl, let value = hit.1 as? T else {
            if age < 0 || age >= ttl { catalogCache[key] = nil }
            return nil
        }
        return value
    }
    private func store<T>(_ key: String, _ value: T) -> T {
        if catalogCache.count > 200 { catalogCache.removeAll() }
        catalogCache[key] = (Date(), value)
        return value
    }
    /// The server caches a degraded (anonymous/generic) answer for
    /// only ~60s so recovery shows quickly; storing it here for the
    /// full client TTL (modes 900s, shelf 300s, detail 600s) pinned
    /// the generic draw long after the platform account recovered.
    private func isDegraded(_ response: HTTPURLResponse,
                            provider: String? = nil) -> Bool {
        let names = Self.degradedPlatforms(
            headerValue: response.value(
                forHTTPHeaderField: "X-Imun-Platform-Degraded"))
        return provider.map { names.contains($0) } ?? !names.isEmpty
    }

    /// Normalized platform list from the degraded header:
    /// trimmed, lowercased, de-duplicated, order preserved.
    nonisolated static func degradedPlatforms(headerValue: String?) -> [String] {
        guard let headerValue else { return [] }
        var seen = Set<String>()
        return headerValue.split(separator: ",")
            .map { $0.trimmingCharacters(in: .whitespaces).lowercased() }
            .filter { !$0.isEmpty && seen.insert($0).inserted }
    }

    /// Platforms worth a fresh notice: never notified, or last
    /// notified at least half an hour ago (a clock moved back
    /// re-arms instead of muting until wall time catches up).
    /// Per platform, not per header value: "qishui" followed by
    /// "netease,qishui" used to toast twice for the same outage.
    nonisolated static func platformsToNotify(
        _ platforms: [String], lastNotified: [String: Date],
        now: Date) -> [String] {
        platforms.filter { platform in
            guard let last = lastNotified[platform] else { return true }
            let age = now.timeIntervalSince(last)
            return age < 0 || age >= 1800
        }
    }
    var email: String? { loginState?.email }
    var userID: Int? { loginState?.userID }
    /// Stored display name; nil/empty means show the email prefix.
    var displayName: String? {
        let name = loginState?.displayName?
            .trimmingCharacters(in: .whitespacesAndNewlines)
        return (name?.isEmpty ?? true) ? nil : name
    }
    var hasAvatar: Bool {
        loginState?.hasAvatar ?? ((loginState?.avatarVersion ?? 0) > 0)
    }
    /// Avatar image bytes for the library page; nil = default
    /// imun icon. Fetched after login/launch, replaced on upload.
    @Published private(set) var avatarData: Data?
    /// Serializes profile reads/writes (rename, avatar upload /
    /// delete, refresh). Their responses are whole-profile
    /// snapshots guarded only by avatarVersion, which does not
    /// move on a rename: an avatar response snapshotted before a
    /// rename landed after it at the same version and reverted
    /// the name locally, and a rename response rejected as stale
    /// left the old name under a "名字已修改" toast. One chain
    /// makes every snapshot apply in request order.
    private var profileChain: Task<Void, Never>?

    private func serializedProfile<T>(
        _ operation: @escaping @MainActor () async throws -> T
    ) async throws -> T {
        let previous = profileChain
        let task = Task { @MainActor in
            if let previous { await previous.value }
            return try await operation()
        }
        profileChain = Task { _ = try? await task.value }
        return try await task.value
    }
    var isLoggedIn: Bool { loginState != nil }

    init(address: String? = Bundle.main.object(forInfoDictionaryKey: "IMUN_SERVER_URL") as? String) {
        let config = URLSessionConfiguration.ephemeral
        config.httpCookieStorage = nil
        config.urlCredentialStorage = nil
        config.urlCache = nil
        network = URLSession(configuration: config, delegate: ImunRedirectPolicy(), delegateQueue: nil)
        let text = (address ?? "").trimmingCharacters(in: CharacterSet(charactersIn: "/"))
        let url = URL(string: text)
        baseURL = url?.scheme == "https" && url?.host != nil && url?.user == nil && url?.password == nil
            && url?.query == nil && url?.fragment == nil ? url : nil
        if let data = ProviderCredentialDefaults.shared.data(forKey: Self.sessionKey),
           var saved = try? JSONDecoder().decode(ImunSession.self, from: data),
           saved.expiry > Date(),
           saved.origin == text || saved.origin == baseURL?.absoluteString,
           !saved.token.isEmpty {
            // Normalize to the URL's own spelling: the pending-
            // revocation check compares against
            // baseURL.absoluteString, and a session saved under
            // the raw config text (host case, trailing slash)
            // made logout's revocation record look foreign and
            // get dropped undelivered.
            if let baseURL { saved.origin = baseURL.absoluteString }
            loginState = saved
        } else {
            ProviderCredentialDefaults.shared.removeObject(forKey: Self.sessionKey)
        }
        // Re-send a revocation a previous launch could not deliver
        // (app killed mid-logout, offline). Runs whether or not a
        // (possibly different) account is signed in now: the pending
        // token belongs to its own refresh chain.
        Task { @MainActor [weak self] in
            await self?.retryPendingRevocation()
        }
        if loginState != nil {
            Task { @MainActor [weak self] in
                await self?.refreshProfile()
            }
        }
    }

    /// Cap by unicode scalars, the way the server counts length:
    /// prefix(32) counts graphemes, so a 32-grapheme emoji name
    /// passed here and 422'd there (registration then silently
    /// retried nameless).
    nonisolated static func cappedScalars(_ value: String, _ limit: Int) -> String {
        guard limit > 0 else { return "" }
        var result = ""
        var used = 0
        for character in value {
            let width = character.unicodeScalars.count
            guard used + width <= limit else { break }
            result.append(character)
            used += width
        }
        return result
    }

    func authenticate(email: String, password: String, register: Bool,
                      displayName: String = "") async throws {
        guard let baseURL else { throw ImunAPIError.invalidServerURL }
        let id = UUID()
        loginAttempt = id
        let user = email.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        var payload = ["email": user, "password": password]
        let name = Self.cappedScalars(displayName.trimmingCharacters(in: .whitespacesAndNewlines), 32)
        if register && !name.isEmpty { payload["display_name"] = name }
        let path = register ? "v1/auth/register" : "v1/auth/login"
        let data: Data
        do {
            (data, _) = try await send(path, method: "POST",
                                       body: try JSONEncoder().encode(payload))
        } catch let error as ImunAPIError {
            // An older server rejects the unknown display_name field
            // (422) and would fail every registration; retry once
            // without it. The name can be set later from 我的.
            // Only the unknown-field answer means an older
            // server: any other 422 (invisible-only name, short
            // password) retried nameless used to register the
            // account anyway, without the required name, and
            // spent a second auth-bucket attempt doing it.
            guard register, payload["display_name"] != nil,
                  case .serverStatus(422, let message) = error,
                  Self.isUnknownDisplayNameField(message)
            else { throw error }
            payload.removeValue(forKey: "display_name")
            (data, _) = try await send(path, method: "POST",
                                       body: try JSONEncoder().encode(payload))
        }
        let token: ImunTokenResponse = try decode(data)
        guard id == loginAttempt else { throw CancellationError() }
        guard token.userID > 0, token.expiresIn > 0, !token.accessToken.isEmpty else { throw ImunAPIError.decoding }
        let value = ImunSession(email: user, userID: token.userID, token: token.accessToken,
                                expiry: Date().addingTimeInterval(Double(token.expiresIn)), origin: baseURL.absoluteString,
                                displayName: token.displayName, avatarVersion: token.avatarVersion,
                                hasAvatar: token.hasAvatar ?? ((token.avatarVersion ?? 0) > 0))
        avatarData = nil
        try commitSession(value)
        if token.hasAvatar == true {
            Task { @MainActor [weak self] in await self?.fetchAvatar() }
        }
        tokenRevision = UUID()
        ImunFavoritesStore.shared.clear()
        AccountStore.shared.imunSessionChanged()
        Task { await ImunFavoritesStore.shared.refresh() }
    }

    /// Whether a 422 detail is the older-server unknown-field
    /// answer for display_name, the one registration failure a
    /// nameless retry can actually fix.
    nonisolated static func isUnknownDisplayNameField(
        _ message: String) -> Bool {
        message.contains("display_name")
    }

    /// Invalidates a pending authenticate call without changing the current
    /// session. The request task may still finish at the transport layer, but
    /// its response can no longer be committed.
    func cancelAuthentication() {
        loginAttempt = UUID()
    }

    private func commitSession(_ value: ImunSession) throws {
        guard ProviderCredentialDefaults.shared.set(try JSONEncoder().encode(value), forKey: Self.sessionKey) else {
            throw ImunAPIError.keychain
        }
        // A different imun account must not inherit the previous
        // account's cached shelf/search/detail pages; token renewal
        // for the same account keeps the cache.
        if loginState?.userID != value.userID {
            catalogCache.removeAll()
            degradedNotice = [:]
        }
        loginState = value
    }

    /// Sliding token renewal: refresh well before expiry so an
    /// actively used device never lands on the login screen at the
    /// 14-day mark. Same account, so tokenRevision (which keys
    /// favorites/lists reloads) deliberately does not change.
    /// Failures throttle to one attempt an hour; a 401 from the
    /// refresh itself logs out via send(), like any request.
    func refreshSessionIfNeeded() {
        guard let session = loginState, !refreshInFlight else { return }
        let remaining = session.expiry.timeIntervalSinceNow
        guard remaining > 0, remaining < 3 * 24 * 3600 else { return }
        // A future stamp (clock rollback) must not throttle
        // renewal until wall time catches up with it.
        if let last = lastRefreshAttempt {
            let since = Date().timeIntervalSince(last)
            if since >= 0, since < 3600 { return }
        }
        refreshInFlight = true
        lastRefreshAttempt = Date()
        let revision = tokenRevision
        let replacedToken = session.token
        Task { @MainActor [weak self] in
            guard let self else { return }
            defer { self.refreshInFlight = false }
            do {
                let (data, _) = try await self.send("v1/auth/refresh", method: "POST",
                                                    body: Data("{}".utf8), authenticated: true)
                let token: ImunTokenResponse = try self.decode(data)
                // A password change (or re-login) during the
                // refresh replaces the token; committing this
                // older-binding token over it would log the
                // device out on the next request.
                guard revision == self.tokenRevision,
                      self.loginState?.token == replacedToken,
                      self.loginState?.userID == token.userID,
                      token.expiresIn > 0, !token.accessToken.isEmpty,
                      let baseURL = self.baseURL, let email = self.loginState?.email
                else { return }
                try self.commitSession(ImunSession(
                    email: email, userID: token.userID, token: token.accessToken,
                    expiry: Date().addingTimeInterval(Double(token.expiresIn)),
                    origin: baseURL.absoluteString,
                    displayName: token.displayName ?? self.loginState?.displayName,
                    avatarVersion: token.avatarVersion ?? self.loginState?.avatarVersion,
                    hasAvatar: token.hasAvatar ?? self.loginState?.hasAvatar))
            } catch {
                // Keep the current token; the throttle above bounds
                // retries and expiry still logs out cleanly.
            }
        }
    }

    /// Change the imun password. The server revokes every other
    /// device's token and returns a fresh one for this device.
    func changePassword(current: String, new: String) async throws {
        // In the profile chain: its token snapshot carries
        // name/avatar state and must not land over a rename or
        // avatar change that committed after it was taken.
        try await serializedProfile {
            try await self.changePasswordLocked(current: current, new: new)
        }
    }

    private func changePasswordLocked(current: String, new: String) async throws {
        struct Body: Encodable { let current: String; let password: String }
        let body = try JSONEncoder().encode(Body(current: current, password: new))
        let (data, _) = try await send("v1/me/password", method: "POST",
                                       body: body, authenticated: true)
        let token: ImunTokenResponse = try decode(data)
        guard let baseURL, let email = loginState?.email,
              loginState?.userID == token.userID,
              token.expiresIn > 0, !token.accessToken.isEmpty
        else { throw ImunAPIError.decoding }
        try commitSession(ImunSession(
            email: email, userID: token.userID, token: token.accessToken,
            expiry: Date().addingTimeInterval(Double(token.expiresIn)),
            origin: baseURL.absoluteString,
            displayName: token.displayName ?? loginState?.displayName,
            avatarVersion: token.avatarVersion ?? loginState?.avatarVersion,
            hasAvatar: token.hasAvatar ?? loginState?.hasAvatar))
        // The token rotated: requests still in flight under the old
        // one must not commit over the new session (the refresh race
        // `refreshSessionIfNeeded` guards on this revision), and
        // revision-keyed views reload. Same account, so deliberately
        // no `imunSessionChanged()`: that path resets the player
        // queue, clears the catalog snapshot and cancels like tasks,
        // none of which a password change should do. Favorites keep
        // their snapshot, so hearts do not flicker.
        tokenRevision = UUID()
    }

    /// Pull name/avatar state from the server (another device may
    /// have renamed or re-avatarted) and the avatar bytes if any.
    func refreshProfile() async {
        _ = try? await serializedProfile { await self.refreshProfileLocked() }
    }

    private func refreshProfileLocked() async {
        guard isLoggedIn else { return }
        do {
            let (data, _) = try await send("v1/me/profile", authenticated: true)
            let profile: ImunProfile = try decode(data)
            let versionChanged = profile.avatarVersion != (loginState?.avatarVersion ?? 0)
            guard applyProfile(profile) else { return }
            if profile.hasAvatar {
                if avatarData == nil || versionChanged { await fetchAvatar() }
            } else {
                avatarData = nil
            }
        } catch {
            // Older server without profile routes: keep local state.
        }
    }

    func updateDisplayName(_ name: String) async throws {
        try await serializedProfile {
            let trimmed = Self.cappedScalars(name.trimmingCharacters(in: .whitespacesAndNewlines), 32)
            guard !trimmed.isEmpty else { throw ImunAPIError.server("名字不能为空") }
            let body = try JSONEncoder().encode(["display_name": trimmed])
            let (data, _) = try await self.send("v1/me/profile", method: "PATCH",
                                           body: body, authenticated: true)
            // A snapshot rejected as stale (another device moved
            // the avatar meanwhile) must not leave the old name
            // under the success toast: reconcile from the server.
            if !self.applyProfile(try self.decode(data)) {
                await self.refreshProfileLocked()
            }
        }
    }

    /// Upload a downsized JPEG avatar; the server validates magic
    /// bytes and caps size, this just ships the bytes.
    func uploadAvatar(_ jpeg: Data) async throws {
        try await serializedProfile {
            let (data, _) = try await self.send(
                "v1/me/avatar", method: "PUT", body: jpeg,
                authenticated: true,
                extraHeaders: ["Content-Type": "image/jpeg"])
            if self.applyProfile(try self.decode(data), avatarAuthoritative: true) {
                self.avatarData = jpeg
            } else {
                await self.refreshProfileLocked()
            }
        }
    }

    func deleteAvatar() async throws {
        try await serializedProfile {
            let (data, _) = try await self.send("v1/me/avatar", method: "DELETE",
                                           authenticated: true)
            if self.applyProfile(try self.decode(data), avatarAuthoritative: true) {
                self.avatarData = nil
            } else {
                await self.refreshProfileLocked()
            }
        }
    }

    private func fetchAvatar() async {
        guard isLoggedIn else { return }
        let revision = tokenRevision
        let version = loginState?.avatarVersion ?? 0
        if let (data, _) = try? await send("v1/me/avatar", authenticated: true),
           !data.isEmpty,
           // An upload/delete that landed while this fetch was in
           // flight owns avatarData now; the fetched bytes are
           // the older image.
           revision == tokenRevision,
           (loginState?.avatarVersion ?? 0) == version, hasAvatar {
            avatarData = data
        }
    }

    /// Apply a profile snapshot unless it is older than the one
    /// already held. avatarVersion only moves forward on the
    /// server, so a response carrying a smaller version is a
    /// stale snapshot (a refresh that raced an upload, a rename
    /// response that raced a delete) and applying it rolled the
    /// name/avatar state back. An old server's delete answered
    /// version 0; the avatar endpoints themselves are
    /// authoritative for that one case. Returns whether the
    /// snapshot was applied.
    @discardableResult
    private func applyProfile(_ profile: ImunProfile,
                              avatarAuthoritative: Bool = false) -> Bool {
        guard var session = loginState else { return false }
        // A profile response that raced a logout + sign-in as a
        // different account describes the previous account:
        // applying it stamped that name/avatar state (and, on
        // upload, its image) onto the new session.
        if let profileUserID = profile.userID,
           profileUserID != session.userID {
            return false
        }
        let current = session.avatarVersion ?? 0
        if profile.avatarVersion < current,
           !(avatarAuthoritative && profile.avatarVersion == 0) {
            return false
        }
        session.displayName = profile.displayName
        session.avatarVersion = profile.avatarVersion
        session.hasAvatar = profile.hasAvatar
        try? commitSession(session)
        return true
    }

    func logout() {
        cancelAuthentication()
        let session = loginState
        // Persist the pending revocation BEFORE clearing the
        // session: if the app is killed before the request lands,
        // the next launch re-sends it instead of leaving the token
        // valid server-side for its whole lifetime.
        if let session, session.expiry > Date() {
            var pending = Self.loadPendingRevocations()
            pending.removeAll { $0.token == session.token }
            pending.append(ImunPendingRevocation(
                token: session.token, expiry: session.expiry,
                origin: session.origin))
            Self.savePendingRevocations(pending)
        }
        ProviderCredentialDefaults.shared.removeObject(forKey: Self.sessionKey)
        loginState = nil
        avatarData = nil
        tokenRevision = UUID()
        catalogCache.removeAll()
        degradedNotice = [:]
        ImunFavoritesStore.shared.clear()
        AccountStore.shared.imunSessionChanged()
        // Revoke the token server-side too, so a copied token dies
        // with the logout. Local state is already cleared above and
        // stays cleared whatever the server answers.
        Task { @MainActor [weak self] in
            await self?.retryPendingRevocation()
        }
    }

    /// Stored pending revocations, oldest first. The previous
    /// build stored a single record object; decode that shape
    /// too so an undelivered revocation survives the upgrade.
    private static func loadPendingRevocations()
        -> [ImunPendingRevocation] {
        guard let data = ProviderCredentialDefaults.shared.data(
            forKey: pendingRevocationKey) else { return [] }
        if let queue = try? JSONDecoder().decode(
            [ImunPendingRevocation].self, from: data) {
            return queue
        }
        if let single = try? JSONDecoder().decode(
            ImunPendingRevocation.self, from: data) {
            return [single]
        }
        return []
    }

    private static func savePendingRevocations(
        _ pending: [ImunPendingRevocation]) {
        if pending.isEmpty {
            ProviderCredentialDefaults.shared.removeObject(
                forKey: pendingRevocationKey)
        } else if let data = try? JSONEncoder().encode(pending) {
            _ = ProviderCredentialDefaults.shared.set(
                data, forKey: pendingRevocationKey)
        }
    }

    /// Deliver a stored logout revocation, if any. Cleared only on
    /// a definitive answer: success, or 401 (the server rejects the
    /// token as forged/garbled, so re-sending can never help).
    /// Network failures, 429 and 5xx keep the record for the next
    /// launch. Single-flight so logout + launch retry cannot race
    /// two sends (the endpoint is idempotent, but the clear below
    /// must not drop a newer pending record).
    private func retryPendingRevocation() async {
        guard !revocationInFlight, let baseURL else { return }
        let pending = Self.loadPendingRevocations()
        guard !pending.isEmpty else { return }
        revocationInFlight = true
        defer { revocationInFlight = false }
        var settled: Set<String> = []
        for record in pending {
            guard record.origin == baseURL.absoluteString,
                  !record.token.isEmpty else {
                // Written against another server build/origin:
                // this build can never deliver it, and keeping
                // it would block every later record behind it.
                settled.insert(record.token)
                continue
            }
            do {
                // authenticated: false -- the bearer rides
                // explicitly, and a 401 here must not log out a
                // newer session.
                _ = try await send("v1/auth/logout", method: "POST",
                                   body: Data("{}".utf8),
                                   timeout: 8,
                                   bearerOverride: record.token)
                settled.insert(record.token)
            } catch ImunAPIError.serverStatus(let status, _)
                        where status != 401 {
                continue
            } catch ImunAPIError.unauthorized {
                // Definitive: the server rejects the token as
                // forged/garbled, so re-sending can never help.
                settled.insert(record.token)
            } catch {
                continue
            }
        }
        guard !settled.isEmpty else { return }
        // Remove only what settled, re-reading first: a logout
        // that landed during the sends appended a newer record
        // that must survive this cleanup.
        Self.savePendingRevocations(
            Self.loadPendingRevocations().filter {
                !settled.contains($0.token)
            })
    }

    struct Mode: Decodable, Identifiable, Sendable {
        let id: String
        let title: String
    }

    func modes(force: Bool = false) async throws -> [Mode] {
        if !force, let hit: [Mode] = cached("modes", ttl: 900) { return hit }
        let (data, response) = try await send("v1/catalog/modes",
            query: force ? [.init(name: "refresh", value: "true")] : [],
            timeout: Self.catalogTimeout, surfaceDegraded: true)
        let decoded: [Mode] = try await decodeOffMain(data)
        // Duplicate ids glitch the tile row's ForEach identity and
        // a blank title renders an empty tile; first sighting wins.
        var seen = Set<String>()
        let modes = decoded.filter {
            !$0.id.isEmpty && $0.id.count <= 64
                && !$0.title.trimmingCharacters(
                    in: .whitespacesAndNewlines).isEmpty
                && seen.insert($0.id).inserted
        }
        return isDegraded(response, provider: "qishui")
            ? modes : store("modes", modes)
    }

    func modeSongs(_ mode: Mode) async throws -> [ImunCatalogItem] {
        guard !mode.id.isEmpty, mode.id.count <= 64,
              mode.id.utf8.allSatisfy({ (48...57).contains($0)
                  || (65...90).contains($0) || (97...122).contains($0)
                  || $0 == 95 }) else {
            throw ImunAPIError.decoding
        }
        // Server budget for list+feed is 25s; five seconds of
        // margin covers the response trip on mobile without
        // spinning past the last answerable moment.
        let (data, _) = try await send("v1/catalog/modes/\(mode.id)",
                                       authenticated: true,
                                       timeout: Self.feedTimeout)
        return try await decodeOffMain(data)
    }

    func playlists(provider: String, force: Bool = false) async throws -> [ImunCatalogItem] {
        if !force, let hit: [ImunCatalogItem] = cached("playlists:\(provider)", ttl: 300) { return hit }
        if provider == "radio" {
            let (data, response) = try await send("v1/catalog/radios",
                query: force ? [.init(name: "refresh", value: "true")] : [],
                timeout: Self.catalogTimeout, surfaceDegraded: true)
            let items: [ImunCatalogItem] = try await decodeOffMain(data)
            // The playlist shelf filters kind/provider; the radio
            // shelf did not, so a malformed row rendered as a
            // radio card that opened the wrong detail route.
            let radios = items.filter {
                $0.provider == "qishui" && $0.kind == "radio"
                    && !$0.title.isEmpty
            }
            return isDegraded(response, provider: "qishui")
                ? radios : store("playlists:\(provider)", radios)
        }
        var query: [URLQueryItem] = [.init(name: "provider", value: provider)]
        if force { query.append(.init(name: "refresh", value: "true")) }
        let (data, response) = try await send("v1/catalog/playlists", query: query,
                                              timeout: Self.catalogTimeout,
                                              surfaceDegraded: true)
        let items: [ImunCatalogItem] = try await decodeOffMain(data)
        let shelf = items.filter {
            $0.provider == provider
                && ($0.kind == "playlist" || $0.kind == "radio")
                && !$0.title.isEmpty
        }
        return isDegraded(response, provider: provider)
            ? shelf : store("playlists:\(provider)", shelf)
    }

    func searchSongs(query: String, limit: Int, offset: Int, force: Bool = false) async throws -> ImunSongPage {
        // The server searches at most 200 scalars; cap here too so
        // the cache key names the query actually sent (a long paste
        // used to 422 and the retry button replayed the same 422).
        let query = String(String.UnicodeScalarView(
            Array(query.unicodeScalars.prefix(200))))
        // Clamp to the server's Query bounds and never send a
        // blank query: both 422'd, and the retry button then
        // replayed the same 422 instead of searching.
        let limit = min(max(limit, 1), 100)
        let offset = min(max(offset, 0), 100000)
        if SearchKeywords.cleaned(query).isEmpty {
            return ImunSongPage(items: [], hasMore: false,
                                unavailable: [])
        }
        // Fold width/case and whitespace runs like the server
        // cache key: "ＡＢＣ", "abc" and "晴  天" are one
        // search, not three cache entries.
        let folded = query.folding(
            options: [.caseInsensitive, .widthInsensitive],
            locale: nil)
            .split(whereSeparator: { $0.isWhitespace })
            .joined(separator: " ")
        let cacheKey = "search:\(folded):\(limit):\(offset)"
        if !force, let hit: ImunSongPage = cached(cacheKey, ttl: 300) { return hit }
        var queryItems: [URLQueryItem] = [
            .init(name: "q", value: query), .init(name: "offset", value: String(offset)),
            .init(name: "limit", value: String(limit))
        ]
        if force { queryItems.append(.init(name: "refresh", value: "true")) }
        // Server search budget is 26s (serial account+corpus legs);
        // five seconds of margin keeps the partial page reachable
        // on weak networks instead of timing out as it answers.
        let (data, response) = try await send("v1/catalog/search/songs",
                                              query: queryItems,
                                              authenticated: true, timeout: 31,
                                              surfaceDegraded: true)
        let items: [ImunCatalogItem] = try await decodeOffMain(data)
        let partial = response.value(forHTTPHeaderField: "X-Imun-Unavailable") ?? ""
        let page = ImunSongPage(items: items.filter {
                            $0.kind == "song" && !$0.title.isEmpty
                                && ["netease", "qishui"].contains($0.provider)
                        },
                            hasMore: response.value(forHTTPHeaderField: "X-Imun-More") == "1",
                            unavailable: partial.split(separator: ",").map { String($0) })
        // A partial page (one provider down) must not be cached: the
        // missing provider would stay missing for the whole TTL.
        // A degraded page (anonymous/corpus draw) likewise: the
        // server re-asks after ~60s, this cache would pin it 300s.
        return page.unavailable.isEmpty && !isDegraded(response)
            ? store(cacheKey, page) : page
    }

    func playlist(_ item: ImunCatalogItem, force: Bool = false) async throws -> ImunCatalogDetail {
        // A song/album item must not fetch a playlist route. A
        // leading-zero id ("0123", from a legacy favorite or
        // snapshot) is the same playlist as "123" everywhere
        // else; normalize it instead of failing the open (and
        // every retry) with a decoding error. All-zero is a
        // placeholder, not an id.
        let remoteID = String(item.id.drop(while: { $0 == "0" }))
        guard ["netease", "qishui"].contains(item.provider),
              item.kind == "playlist" || item.kind == "radio",
              (1...20).contains(item.id.utf8.count), !remoteID.isEmpty,
              item.id.utf8.allSatisfy({ (48...57).contains($0) }) else { throw ImunAPIError.decoding }
        if !force, item.kind != "radio",
           let hit: ImunCatalogDetail = cached("playlist:\(item.key)", ttl: 600) { return hit }
        let route = item.kind == "radio" ? "radios/\(remoteID)" : "playlists/\(item.provider)/\(remoteID)"
        // force must reach the server too: bypassing only the
        // phone cache still returned the server-cached detail for
        // its whole TTL. (Radio feeds are never server-cached.)
        let query: [URLQueryItem] = force && item.kind != "radio"
            ? [.init(name: "refresh", value: "true")] : []
        // Radio feeds draw for up to 25s server-side; playlist
        // details cap at 18s. Both get five seconds of trip
        // margin, not ten seconds of dead spinner.
        let (data, response) = try await send(
            "v1/catalog/" + route, query: query,
            // Radio feed draws require imun login server-side
            // (dig round 7); playlist detail stays anonymous.
            authenticated: item.kind == "radio",
            timeout: item.kind == "radio" ? Self.feedTimeout : Self.catalogTimeout,
            surfaceDegraded: true)
        let value: ImunCatalogDetail = try await decodeOffMain(data)
        guard value.provider == item.provider, value.id == remoteID, value.kind == item.kind else { throw ImunAPIError.decoding }
        // Radio details are feed batches, not immutable playlists:
        // caching one for 600s handed the same batch to every
        // re-entry/refresh inside the window. Degraded details
        // (anonymous shell) likewise stay uncached.
        return item.kind == "radio"
            || isDegraded(response, provider: item.provider)
            ? value : store("playlist:\(item.key)", value)
    }

    func favorites() async throws -> [ImunFavorite] {
        let (data, _) = try await send("v1/me/favorites", authenticated: true)
        return try await decodeOffMain(data)
    }

    /// Server-side id normalization (`_normalize_remote_id`):
    /// leading-zero variants of a numeric NetEase/Qishui/Bodian id
    /// ("0123") are the same song as "123" and read back stripped.
    /// Response checks must compare normalized ids, or a stored
    /// favorite/playlist song is reported to the user as a failure.
    nonisolated static func normalizedRemoteID(provider: String, id: String) -> String {
        // Mirror the server's clean_remote_id +
        // _normalize_remote_id exactly: whitespace, control and
        // invisible format characters vanish for every provider
        // ("1 2\u{200B}3" stores as "123"), and a numeric
        // provider's unicode digit spellings (fullwidth,
        // Arabic-Indic) fold to ASCII before leading zeros
        // strip. Comparing the raw spelling against the stored
        // echo reported successful adds as failures and lit no
        // heart for the stored copy.
        let formatScalars: Set<Unicode.Scalar> = [
            "\u{00AD}", "\u{061C}", "\u{180E}", "\u{200B}",
            "\u{200E}", "\u{200F}", "\u{202A}", "\u{202B}",
            "\u{202C}", "\u{202D}", "\u{202E}", "\u{2060}",
            "\u{2061}", "\u{2062}", "\u{2063}", "\u{2064}",
            "\u{2066}", "\u{2067}", "\u{2068}", "\u{2069}",
            "\u{FEFF}",
        ]
        let cleaned = String(String.UnicodeScalarView(
            id.unicodeScalars.filter {
                !CharacterSet.whitespacesAndNewlines.contains($0)
                    && !CharacterSet.controlCharacters.contains($0)
                    && !formatScalars.contains($0)
            }))
        guard ["netease", "qishui", "bodian"].contains(provider),
              !cleaned.isEmpty else { return cleaned }
        var digits = ""
        for scalar in cleaned.unicodeScalars {
            let properties = scalar.properties
            guard properties.numericType == .decimal
                    || properties.numericType == .digit,
                  let value = properties.numericValue,
                  value >= 0, value <= 9,
                  value == value.rounded()
            else { return cleaned }
            digits += String(Int(value))
        }
        let stripped = digits.drop(while: { $0 == "0" })
        return stripped.isEmpty ? "0" : String(stripped)
    }

    func addFavorite(_ item: ImunCatalogItem) async throws -> ImunFavorite {
        guard let create = ImunFavoriteCreate(item) else {
            throw ImunAPIError.server("这项内容信息不完整，暂时无法收藏")
        }
        let body = try JSONEncoder().encode(create)
        let (data, _) = try await send("v1/me/favorites", method: "POST", body: body, authenticated: true)
        let result: ImunFavorite = try decode(data)
        let expected = Self.normalizedRemoteID(
            provider: item.provider, id: create.remoteID)
        guard result.key == "\(item.provider)/\(item.kind)/\(expected)" else {
            throw ImunAPIError.decoding
        }
        return result
    }

    func removeFavorite(id: Int) async throws {
        _ = try await send("v1/me/favorites/\(id)", method: "DELETE", authenticated: true)
    }

    /// Seconds a server resolve may take before the client gives
    /// up. A cache hit answers in well under a second; a miss runs
    /// the server's own source race inside its 9-second budget, so
    /// the cap sits above that (plus network jitter on mobile data)
    /// and still bounds a hung server.
    nonisolated static let serverResolveTimeout: TimeInterval = 14

    /// Asks the server to resolve one song through the account's
    /// managed sources (`POST v1/me/resolve`) — the only playback
    /// resolution the client has; no script is stored or run
    /// on-device. Callers pass the tier they want (playback: the
    /// user's quality preference; a manual switch: its tier);
    /// `quality` nil would be the server's automatic order and no
    /// playback path sends it. Every failure throws: no
    /// session is `unauthorized`, a 404 carries the server's
    /// detail (no sources vs every source failed), and transport
    /// errors pass through. Cancelling the calling task (a skip)
    /// cancels the request. The server writes the playback log for
    /// its own resolve, so the client reports nothing.
    func resolveOnServer(_ query: UnblockQuery, quality: AudioQuality?,
                         purpose: String? = nil) async throws -> ImunResolveResult {
        guard isLoggedIn else { throw ImunAPIError.unauthorized }
        let body = try JSONEncoder().encode(
            ImunResolveRequest(query: query, quality: quality, purpose: purpose))
        // Cache-fill (purpose=prefetch) runs the server's longer
        // background budget (12s) and nobody is waiting on it;
        // playback keeps the tighter cap.
        let (data, _) = try await send(
            "v1/me/resolve", method: "POST", body: body,
            authenticated: true,
            timeout: purpose == "prefetch"
                ? Self.serverResolveTimeout + 4
                : Self.serverResolveTimeout)
        return try decode(data)
    }

    /// Server prefetch for the next queue tracks: the server
    /// resolves and caches them in the background (202, no playback
    /// log — they are not plays) so the switch is a cache hit.
    /// Failures are silent to the user, but the result is returned
    /// so the caller can retry a failed warm-up instead of
    /// treating one dropped request as warmed. `true` means the
    /// server accepted/queued them; the background resolves
    /// themselves can still fail, in which case playback
    /// re-resolves (joining the same race if it is still running).
    @discardableResult
    func prefetchOnServer(_ queries: [UnblockQuery], quality: AudioQuality?,
                          priority: String = "next") async -> Bool {
        // "head" is playlist-open preheat: the server queues it
        // behind the next-track window and never lets it supersede
        // that window. Older servers ignore the extra field.
        struct Batch: Encodable {
            let items: [ImunResolveRequest]
            let priority: String
        }
        guard isLoggedIn, !queries.isEmpty,
              let body = try? JSONEncoder().encode(Batch(items: queries.map {
                  ImunResolveRequest(query: $0, quality: quality)
              }, priority: priority))
        else { return false }
        do {
            let (data, _) = try await send("v1/me/prefetch", method: "POST", body: body,
                                           authenticated: true, timeout: 15)
            // 202 with dropped > 0 means the server queue was full
            // of stale items and these tracks were NOT queued:
            // reporting success suppressed the 30s retry and left
            // the next tracks cold until the 3-minute rewarm.
            struct Counts: Decodable { let dropped: Int }
            if let counts = try? JSONDecoder().decode(Counts.self, from: data),
               counts.dropped > 0 {
                return false
            }
            return true
        } catch {
            return false
        }
    }

    private static func transportMessage(for code: URLError.Code) -> String {
        switch code {
        case .timedOut: return "请求超时，请稍后重试"
        case .notConnectedToInternet: return "网络未连接，请检查网络后重试"
        case .networkConnectionLost: return "网络连接中断，请稍后重试"
        case .cannotFindHost, .cannotConnectToHost, .dnsLookupFailed:
            return "无法连接 imun 服务器，请稍后重试"
        case .secureConnectionFailed, .serverCertificateUntrusted,
             .serverCertificateHasBadDate, .serverCertificateNotYetValid:
            return "与 imun 服务器的安全连接失败"
        case .dataNotAllowed, .internationalRoamingOff:
            return "当前网络不允许使用数据，请检查网络设置"
        default: return "网络请求失败，请稍后重试"
        }
    }

    /// The server flags answers served while a platform is degraded
    /// (`X-Imun-Platform-Degraded: netease,qishui`). Surface it once
    /// per platform (re-arming after half an hour) instead of
    /// silently showing a thinner catalog. Only catalog browsing
    /// surfaces it: the same header rides resolve/prefetch answers,
    /// where the toast popped over playback claiming other sources
    /// were shown when none were.
    private func notePlatformDegraded(_ response: HTTPURLResponse) {
        let platforms = Self.degradedPlatforms(
            headerValue: response.value(
                forHTTPHeaderField: "X-Imun-Platform-Degraded"))
        let now = Date()
        let fresh = Self.platformsToNotify(
            platforms, lastNotified: degradedNotice, now: now)
        guard !fresh.isEmpty else { return }
        for platform in fresh { degradedNotice[platform] = now }
        let names = fresh.map { platform -> String in
            switch platform {
            case "netease": return "网易云"
            case "qishui": return "汽水音乐"
            case "qq": return "QQ音乐"
            case "kugou": return "酷狗音乐"
            case "bodian": return "波点音乐"
            default: return platform
            }
        }
        ToastCenter.shared.show("\(names.joined(separator: "、"))暂时不可用，显示内容可能不完整")
    }

    private func decode<T: Decodable>(_ data: Data) throws -> T {
        do { return try JSONDecoder().decode(T.self, from: data) }
        catch { throw ImunAPIError.decoding }
    }

    /// Large catalog payloads (playlist detail, shelves,
    /// search, mode batches) decode off the main actor: this
    /// class is @MainActor, so the synchronous decode of a
    /// several-thousand-item playlist blocked scrolling and
    /// the tap that was waiting on it.
    private func decodeOffMain<T: Decodable & Sendable>(
        _ data: Data, as type: T.Type = T.self) async throws -> T {
        try await Task.detached(priority: .userInitiated) {
            do { return try JSONDecoder().decode(T.self, from: data) }
            catch { throw ImunAPIError.decoding }
        }.value
    }

    /// URLRequest.timeoutInterval is an idle timeout: a response
    /// drip-feeding a byte at a time reset it forever, so the
    /// total-budget deadline in send() never actually bounded the
    /// wait (the session has no resource timeout either). Race
    /// the transfer against the deadline and report a timeout.
    private func dataWithinBudget(_ request: URLRequest,
                                  deadline: Date) async throws -> (Data, URLResponse) {
        let remaining = deadline.timeIntervalSinceNow
        guard remaining > 0 else { throw URLError(.timedOut) }
        return try await withThrowingTaskGroup(
            of: (Data, URLResponse).self) { group in
            group.addTask { [network] in
                try await network.data(for: request)
            }
            group.addTask {
                try await Task.sleep(for: .seconds(remaining))
                throw URLError(.timedOut)
            }
            defer { group.cancelAll() }
            guard let result = try await group.next() else {
                throw URLError(.timedOut)
            }
            return result
        }
    }

    private func send(_ path: String, query: [URLQueryItem] = [], method: String = "GET",
                      body: Data? = nil, authenticated: Bool = false,
                      timeout: TimeInterval = 28,
                      extraHeaders: [String: String] = [:],
                      bearerOverride: String? = nil,
                      surfaceDegraded: Bool = false,
                      attempt: Int = 0,
                      deadline: Date? = nil) async throws -> (Data, HTTPURLResponse) {
        // Total budget across the retry: a GET that timed out at
        // the full timeout used to retry with a fresh full timeout,
        // doubling the worst-case wait (28s + 28s) before the user
        // saw any error. The retry now spends only what is left of
        // the original budget, and is skipped when too little
        // remains to plausibly succeed.
        let deadline = deadline ?? Date().addingTimeInterval(timeout)
        let remaining = deadline.timeIntervalSinceNow
        let attemptTimeout = attempt == 0 ? timeout : max(remaining, 0)
        guard let baseURL, var parts = URLComponents(url: baseURL.appendingPathComponent(path),
                                                       resolvingAgainstBaseURL: false) else { throw ImunAPIError.invalidServerURL }
        if !query.isEmpty {
            parts.queryItems = query
            parts.percentEncodedQuery = parts.percentEncodedQuery?.replacingOccurrences(of: "+", with: "%2B")
        }
        guard let url = parts.url else { throw ImunAPIError.invalidServerURL }
        let revision = tokenRevision
        let requestUserID = authenticated ? loginState?.userID : nil
        let requestToken = authenticated ? loginState?.token : nil
        var request = URLRequest(url: url, timeoutInterval: attemptTimeout)
        request.httpMethod = method
        request.httpBody = body
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        if body != nil { request.setValue("application/json", forHTTPHeaderField: "Content-Type") }
        for (field, value) in extraHeaders {
            request.setValue(value, forHTTPHeaderField: field)
        }
        if let bearerOverride {
            request.setValue("Bearer \(bearerOverride)", forHTTPHeaderField: "Authorization")
        } else if authenticated {
            guard let session = loginState else { throw ImunAPIError.unauthorized }
            guard session.expiry > Date() else { logout(); throw ImunAPIError.unauthorized }
            request.setValue("Bearer \(session.token)", forHTTPHeaderField: "Authorization")
            refreshSessionIfNeeded()
        }
        let data: Data
        let raw: URLResponse
        do {
            (data, raw) = try await dataWithinBudget(request, deadline: deadline)
        } catch let error as URLError {
            // Transport failures read as raw NSURLError text in
            // toasts otherwise; name the actual problem in Chinese.
            if error.code == .cancelled { throw CancellationError() }
            // One retry for idempotent GETs on transient transport
            // failure: a single dropped connection on mobile data
            // used to blank the shelf/search until a manual retry.
            // Writes never retry here (login/resolve rate limits,
            // duplicate creates); 429 is never retried either.
            if method == "GET", attempt == 0,
               [.timedOut, .networkConnectionLost,
                .cannotConnectToHost].contains(error.code),
               deadline.timeIntervalSinceNow > 3 {
                try await Task.sleep(for: .milliseconds(800))
                return try await send(path, query: query, method: method,
                                      body: body, authenticated: authenticated,
                                      timeout: timeout,
                                      extraHeaders: extraHeaders,
                                      bearerOverride: bearerOverride,
                                      surfaceDegraded: surfaceDegraded,
                                      attempt: attempt + 1,
                                      deadline: deadline)
            }
            throw ImunAPIError.server(Self.transportMessage(for: error.code))
        }
        try Task.checkCancellation()
        // A revision change for a *different* account (or logout)
        // voids the response. A same-account rotation (password
        // change) does not: the write may already have committed
        // server-side, and discarding its 2xx left hearts, lists
        // and names stale until the next refresh.
        if authenticated && revision != tokenRevision
            && loginState?.userID != requestUserID {
            throw CancellationError()
        }
        guard let response = raw as? HTTPURLResponse else { throw ImunAPIError.decoding }
        if authenticated && bearerOverride == nil && response.statusCode == 401 {
            // Only the session that sent this request may be logged
            // out by its 401: an old-token request landing after a
            // password change used to log out the fresh session.
            if loginState?.token == requestToken { logout() }
            throw ImunAPIError.unauthorized
        }
        if surfaceDegraded { notePlatformDegraded(response) }
        guard (200..<300).contains(response.statusCode) else {
            struct Message: Decodable { let detail: String }
            let detail = (try? JSONDecoder().decode(Message.self, from: data))?.detail
            if response.statusCode == 429 {
                // Honor the server's Retry-After instead of a vague
                // "try later": the user can tell a 5-second wait
                // from a minute-long one.
                // Clamp the hint: a proxy/upstream value of -5 or
                // 999999999 read as nonsense in the toast.
                let wait = response.value(forHTTPHeaderField: "Retry-After")
                    .flatMap { Int($0.trimmingCharacters(in: .whitespaces)) }
                    .map { min(max($0, 1), 3600) }
                let hint = wait.map { "操作太频繁，请约 \($0) 秒后重试" }
                    ?? "操作太频繁，请稍后重试"
                throw ImunAPIError.serverStatus(429, wait == nil ? (detail ?? hint) : hint)
            }
            // A proxy-generated 502/503/504 carries an HTML body, not
            // our JSON detail: name it instead of a bare status code.
            let fallback: String
            switch response.statusCode {
            case 502, 503: fallback = "imun 服务暂时不可用，请稍后重试"
            case 504: fallback = "imun 服务响应超时，请稍后重试"
            case 413: fallback = "请求内容过大"
            default: fallback = "请求失败（\(response.statusCode)）"
            }
            if method == "GET", attempt == 0,
               [502, 503, 504].contains(response.statusCode) {
                // Transient gateway/busy answers retry once,
                // honouring a short Retry-After when the server
                // sends one (catalog busy/config-changed).
                let hinted = response.value(
                    forHTTPHeaderField: "Retry-After")
                    .flatMap { Int($0.trimmingCharacters(in: .whitespaces)) }
                // A long Retry-After (platform backoff, up to a
                // minute) is the server saying do not come back
                // yet; clamping it to 3s retried into the same
                // 503 and only lengthened the spinner. A gateway
                // answer that itself took most of the budget must
                // not retry either: the server redoes the whole
                // upstream assembly, so the retry only spins until
                // the client deadline. Fast 502s still retry.
                guard (hinted ?? 1) <= 3 else {
                    throw ImunAPIError.serverStatus(
                        response.statusCode, detail ?? fallback)
                }
                let wait = max(hinted ?? 1, 1)
                guard deadline.timeIntervalSinceNow > timeout / 2,
                      deadline.timeIntervalSinceNow > Double(wait) + 3 else {
                    throw ImunAPIError.serverStatus(
                        response.statusCode, detail ?? fallback)
                }
                try await Task.sleep(for: .seconds(wait))
                return try await send(path, query: query, method: method,
                                      body: body, authenticated: authenticated,
                                      timeout: timeout,
                                      extraHeaders: extraHeaders,
                                      bearerOverride: bearerOverride,
                                      surfaceDegraded: surfaceDegraded,
                                      attempt: attempt + 1,
                                      deadline: deadline)
            }
            throw ImunAPIError.serverStatus(response.statusCode,
                detail ?? fallback)
        }
        return (data, response)
    }
}

struct ImunPersonalList: Decodable, Identifiable {
    let id: Int
    let title: String
}

extension ImunServerAPI {
    /// A playlist song as the server will store it, or nil when
    /// it cannot be stored at all. Encoding the catalog item
    /// verbatim let an overlong id 422, a whitespace-padded id
    /// fail the response check after a successful add, and a
    /// metadata-heavy item blow the 64KB body cap before the
    /// server could drop the unknown keys it never stores.
    nonisolated static func playlistSong(_ item: ImunCatalogItem) -> ImunCatalogItem? {
        let providers = ["netease", "qishui", "qq", "kugou", "bodian"]
        // Send the identity the server stores (see
        // normalizedRemoteID): the raw spelling of a
        // whitespace/format/unicode-digit variant failed the
        // stored-echo check after a successful add.
        let remoteID = normalizedRemoteID(provider: item.provider,
                                          id: item.id)
        guard providers.contains(item.provider), item.kind == "song",
              !remoteID.isEmpty, remoteID.unicodeScalars.count <= 256
        else { return nil }
        let allowed: Set<String> = [
            "album", "artist", "artists", "album_id", "artist_id",
            "qq_mid", "qq_media_mid", "kugou_hash",
            "kugou_album_audio_id", "bodian_music_id",
            "duration_ms", "track_count", "play_count",
        ]
        var metadata: [String: String] = [:]
        for (key, value) in item.metadata where allowed.contains(key) {
            metadata[key] = cappedScalars(
                value.trimmingCharacters(in: .whitespacesAndNewlines), 1024)
        }
        let cover = item.coverURL.trimmingCharacters(
            in: .whitespacesAndNewlines)
        let title = item.title.trimmingCharacters(
            in: .whitespacesAndNewlines)
        return ImunCatalogItem(
            id: remoteID, provider: item.provider, kind: "song",
            title: title.isEmpty ? "未知标题" : cappedScalars(title, 512),
            subtitle: cappedScalars(item.subtitle.trimmingCharacters(
                in: .whitespacesAndNewlines), 1024),
            coverURL: (cover.hasPrefix("https://")
                       || cover.hasPrefix("http://"))
                ? cappedScalars(cover, 2048) : "",
            durationMS: item.durationMS, trackCount: item.trackCount,
            playCount: item.playCount, metadata: metadata)
    }

    func personalLists() async throws -> [ImunPersonalList] {
        let (data, _) = try await send("v1/me/playlists", authenticated: true)
        return try decode(data)
    }
    /// One idempotency key per create intent: the caller mints it
    /// when the user taps create and reuses it on retry, so a lost
    /// response cannot mint a duplicate list.
    func createList(_ title: String, idempotencyKey: String = UUID().uuidString) async throws -> ImunPersonalList {
        let (data, _) = try await send("v1/me/playlists", method: "POST",
            body: JSONEncoder().encode(["title": Self.cappedScalars(title.trimmingCharacters(in: .whitespacesAndNewlines), 512)]), authenticated: true,
            extraHeaders: ["Idempotency-Key": idempotencyKey])
        return try decode(data)
    }
    private struct PlaylistWithSongBody: Encodable {
        let title: String
        let song: ImunCatalogItem
    }
    func createList(_ title: String, with song: ImunCatalogItem,
                    idempotencyKey: String = UUID().uuidString) async throws -> ImunPersonalList {
        guard let clean = Self.playlistSong(song) else {
            throw ImunAPIError.server("这首歌信息不完整，暂时无法加入歌单")
        }
        let body = try JSONEncoder().encode(PlaylistWithSongBody(
            title: Self.cappedScalars(
                title.trimmingCharacters(in: .whitespacesAndNewlines), 512),
            song: clean))
        let (data, _) = try await send("v1/me/playlists/with-song", method: "POST",
            body: body, authenticated: true,
            extraHeaders: ["Idempotency-Key": idempotencyKey])
        return try decode(data)
    }
    func renameList(_ id: Int, title: String) async throws -> ImunPersonalList {
        let (data, _) = try await send("v1/me/playlists/\(id)", method: "PATCH",
            body: JSONEncoder().encode(["title": Self.cappedScalars(title.trimmingCharacters(in: .whitespacesAndNewlines), 512)]), authenticated: true)
        return try decode(data)
    }
    func reorderSongs(_ songs: [ImunCatalogItem], in id: Int) async throws {
        struct Body: Encodable { let songs: [[String]] }
        // One pair per normalized identity: a list holding both
        // variant copies sent a duplicate pair, which the server
        // rejects as a duplicated order list.
        var seen = Set<String>()
        let pairs = songs.compactMap { song -> [String]? in
            let pair = [song.provider, Self.normalizedRemoteID(
                provider: song.provider,
                id: song.id.trimmingCharacters(in: .whitespacesAndNewlines))]
            return seen.insert(pair.joined(separator: "/")).inserted
                ? pair : nil
        }
        let body = try JSONEncoder().encode(Body(songs: pairs))
        _ = try await send("v1/me/playlists/\(id)/songs/order", method: "PUT",
                           body: body, authenticated: true)
    }
    func deleteList(_ id: Int) async throws {
        _ = try await send("v1/me/playlists/\(id)", method: "DELETE", authenticated: true)
    }
    func deleteSong(_ song: ImunCatalogItem, from id: Int) async throws {
        _ = try await send("v1/me/playlists/\(id)/songs",
                           query: [URLQueryItem(name: "provider", value: song.provider),
                                   URLQueryItem(name: "remote_id", value: song.id)],
                           method: "DELETE", authenticated: true)
    }
    func addSong(_ item: ImunCatalogItem, to id: Int) async throws {
        // Verify the stored song the server echoes back, like
        // addFavorite: discarding the body reported success even
        // if the response named a different song.
        guard let clean = Self.playlistSong(item) else {
            throw ImunAPIError.server("这首歌信息不完整，暂时无法加入歌单")
        }
        let (data, _) = try await send("v1/me/playlists/\(id)/songs", method: "POST",
            body: JSONEncoder().encode(clean), authenticated: true)
        let stored: ImunCatalogItem = try decode(data)
        guard stored.provider == clean.provider, stored.kind == "song",
              stored.id == Self.normalizedRemoteID(
                provider: clean.provider, id: clean.id)
        else { throw ImunAPIError.decoding }
    }
    func personalSongs(_ id: Int) async throws -> [ImunCatalogItem] {
        let (data, _) = try await send("v1/me/playlists/\(id)/songs", authenticated: true)
        return try await decodeOffMain(data)
    }
}

// rebuild
// retry2
