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
    var platformName: String { provider == "qishui" ? "汽水音乐" : "网易云" }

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

/// One platform's declared capability, probed by the server when the
/// source was imported: `{"actions":["musicUrl","search"],
/// "qualitys":["128k","flac"]}`. Missing fields decode as empty so a
/// partial probe never fails the whole source list.
struct ImunAudioSourceCapability: Decodable, Sendable {
    let actions: [String]
    let qualitys: [String]

    enum CodingKeys: String, CodingKey { case actions, qualitys }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        actions = try container.decodeIfPresent([String].self, forKey: .actions) ?? []
        qualitys = try container.decodeIfPresent([String].self, forKey: .qualitys) ?? []
    }
}

/// One server-managed LX audio source. The server only returns enabled
/// sources, ordered by `id`; the script runs on-device in the existing
/// LX runtime and is never executed or proxied by the server.
/// `capabilities` is the server-probed declaration per platform, or
/// nil when the script has not been probed; it only seeds the
/// settings-page labels until the script loads on-device.
struct ImunAudioSource: Decodable, Identifiable, Sendable {
    let id: Int
    let name: String
    let version: String
    let script: String
    let enabled: Bool
    let sourceURL: String
    let updatedAt: String
    let capabilities: [String: ImunAudioSourceCapability]?
    enum CodingKeys: String, CodingKey {
        case id, name, version, script, enabled, capabilities
        case sourceURL = "source_url", updatedAt = "updated_at"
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
    init(_ item: ImunCatalogItem) {
        provider = item.provider
        kind = item.kind
        remoteID = item.id
        title = item.title
        subtitle = item.subtitle
        coverURL = item.coverURL
        var values = item.metadata
        if let duration = item.durationMS { values["duration_ms"] = String(duration) }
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
    enum CodingKeys: String, CodingKey {
        case accessToken = "access_token", expiresIn = "expires_in", userID = "user_id"
    }
}

private struct ImunSession: Codable {
    let email: String
    let userID: Int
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
    #if os(iOS)
    nonisolated static let isConfigured = true
    #else
    nonisolated static let isConfigured = Bundle.main.object(forInfoDictionaryKey: "IMUN_SERVER_URL") != nil
    #endif
    private static let sessionKey = "imun.session.v1"
    private let baseURL: URL?
    private let network: URLSession
    @Published private var loginState: ImunSession?
    @Published private(set) var tokenRevision = UUID()
    private var loginAttempt = UUID()
    /// In-memory catalog cache: home/search/playlist views used to
    /// refetch everything on every appearance (4 requests, 0 hits).
    private var catalogCache: [String: (Date, Any)] = [:]
    private func cached<T>(_ key: String, ttl: TimeInterval) -> T? {
        guard let hit = catalogCache[key], Date().timeIntervalSince(hit.0) < ttl,
              let value = hit.1 as? T else { return nil }
        return value
    }
    private func store<T>(_ key: String, _ value: T) -> T {
        if catalogCache.count > 200 { catalogCache.removeAll() }
        catalogCache[key] = (Date(), value)
        return value
    }
    private var audioSourceSyncTask: Task<Void, Never>?
    private var audioSourceSyncRevision: UUID?
    var email: String? { loginState?.email }
    var userID: Int? { loginState?.userID }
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
           let saved = try? JSONDecoder().decode(ImunSession.self, from: data),
           saved.expiry > Date(), saved.origin == text, !saved.token.isEmpty {
            loginState = saved
        }
    }

    func authenticate(email: String, password: String, register: Bool) async throws {
        guard let baseURL else { throw ImunAPIError.invalidServerURL }
        let id = UUID()
        loginAttempt = id
        let user = email.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let body = try JSONEncoder().encode(["email": user, "password": password])
        let path = register ? "v1/auth/register" : "v1/auth/login"
        let (data, _) = try await send(path, method: "POST", body: body)
        let token: ImunTokenResponse = try decode(data)
        guard id == loginAttempt else { throw CancellationError() }
        guard token.userID > 0, token.expiresIn > 0, !token.accessToken.isEmpty else { throw ImunAPIError.decoding }
        let value = ImunSession(email: user, userID: token.userID, token: token.accessToken,
                                expiry: Date().addingTimeInterval(Double(token.expiresIn)), origin: baseURL.absoluteString)
        guard ProviderCredentialDefaults.shared.set(try JSONEncoder().encode(value), forKey: Self.sessionKey) else {
            throw ImunAPIError.keychain
        }
        loginState = value
        tokenRevision = UUID()
        ImunFavoritesStore.shared.clear()
        AccountStore.shared.imunSessionChanged()
        Task { await ImunFavoritesStore.shared.refresh() }
        // A failed source sync must not fail the login; syncAudioSources
        // swallows fetch errors and keeps the local copies.
        Task { await syncAudioSources() }
    }

    /// Invalidates a pending authenticate call without changing the current
    /// session. The request task may still finish at the transport layer, but
    /// its response can no longer be committed.
    func cancelAuthentication() {
        loginAttempt = UUID()
    }

    func logout() {
        cancelAuthentication()
        ProviderCredentialDefaults.shared.removeObject(forKey: Self.sessionKey)
        loginState = nil
        tokenRevision = UUID()
        ImunFavoritesStore.shared.clear()
        // Server-managed sources belong to the account. The 401 and
        // expired-session paths in `send` funnel through here, so
        // they clear managed sources too.
        CustomSourceStore.shared.clearManagedSources()
        AccountStore.shared.imunSessionChanged()
    }

    struct Mode: Decodable, Identifiable, Sendable {
        let id: String
        let title: String
    }

    func modes() async throws -> [Mode] {
        if let hit: [Mode] = cached("modes", ttl: 900) { return hit }
        let (data, _) = try await send("v1/catalog/modes")
        return store("modes", try decode(data) as [Mode])
    }

    func modeSongs(_ mode: Mode) async throws -> [ImunCatalogItem] {
        guard !mode.id.isEmpty, mode.id.allSatisfy({ $0.isLetter || $0.isNumber || $0 == "_" }) else {
            throw ImunAPIError.decoding
        }
        let (data, _) = try await send("v1/catalog/modes/\(mode.id)")
        return try decode(data)
    }

    func playlists(provider: String) async throws -> [ImunCatalogItem] {
        if let hit: [ImunCatalogItem] = cached("playlists:\(provider)", ttl: 300) { return hit }
        if provider == "radio" {
            let (data, _) = try await send("v1/catalog/radios")
            return store("playlists:\(provider)", try decode(data) as [ImunCatalogItem])
        }
        let (data, _) = try await send("v1/catalog/playlists", query: [.init(name: "provider", value: provider)])
        let items: [ImunCatalogItem] = try decode(data)
        return store("playlists:\(provider)",
                     items.filter { $0.provider == provider && ($0.kind == "playlist" || $0.kind == "radio") })
    }

    func searchSongs(query: String, limit: Int, offset: Int) async throws -> ImunSongPage {
        let cacheKey = "search:\(query.lowercased()):\(limit):\(offset)"
        if let hit: ImunSongPage = cached(cacheKey, ttl: 300) { return hit }
        let (data, response) = try await send("v1/catalog/search/songs", query: [
            .init(name: "q", value: query), .init(name: "offset", value: String(offset)),
            .init(name: "limit", value: String(limit))
        ])
        let items: [ImunCatalogItem] = try decode(data)
        let partial = response.value(forHTTPHeaderField: "X-Imun-Unavailable") ?? ""
        return store(cacheKey, ImunSongPage(items: items.filter { $0.kind == "song" },
                            hasMore: response.value(forHTTPHeaderField: "X-Imun-More") == "1",
                            unavailable: partial.split(separator: ",").map { String($0) }))
    }

    func playlist(_ item: ImunCatalogItem) async throws -> ImunCatalogDetail {
        guard ["netease", "qishui"].contains(item.provider), (1...20).contains(item.id.utf8.count),
              item.id.utf8.allSatisfy({ (48...57).contains($0) }) else { throw ImunAPIError.decoding }
        if let hit: ImunCatalogDetail = cached("playlist:\(item.key)", ttl: 600) { return hit }
        let route = item.kind == "radio" ? "radios/\(item.id)" : "playlists/\(item.provider)/\(item.id)"
        let (data, _) = try await send("v1/catalog/" + route)
        let value: ImunCatalogDetail = try decode(data)
        guard value.provider == item.provider, value.id == item.id, value.kind == item.kind else { throw ImunAPIError.decoding }
        return store("playlist:\(item.key)", value)
    }

    func favorites() async throws -> [ImunFavorite] {
        let (data, _) = try await send("v1/me/favorites", authenticated: true)
        return try decode(data)
    }

    func addFavorite(_ item: ImunCatalogItem) async throws -> ImunFavorite {
        let body = try JSONEncoder().encode(ImunFavoriteCreate(item))
        let (data, _) = try await send("v1/me/favorites", method: "POST", body: body, authenticated: true)
        let result: ImunFavorite = try decode(data)
        guard result.key == item.key else { throw ImunAPIError.decoding }
        return result
    }

    func removeFavorite(id: Int) async throws {
        _ = try await send("v1/me/favorites/\(id)", method: "DELETE", authenticated: true)
    }

    /// The account's enabled server-managed audio sources, in server
    /// order. A successful empty array means the server has no enabled
    /// sources; any failure throws instead, so callers can tell "none"
    /// apart from "unknown" and must not clear local copies on error.
    func audioSources() async throws -> [ImunAudioSource] {
        let (data, _) = try await send("v1/me/audio-sources", authenticated: true)
        let items: [ImunAudioSource] = try decode(data)
        // Validate the whole list before returning any of it: syncing a
        // partially valid list would delete the sources it dropped.
        var seen = Set<Int>()
        for item in items {
            guard item.id > 0, seen.insert(item.id).inserted,
                  !item.script.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
                  item.script.utf8.count <= CustomSourceStore.maximumScriptSize
            else { throw ImunAPIError.decoding }
        }
        // The contract returns enabled sources only; a disabled row is
        // treated as absent, so sync removes its local copy.
        return items.filter(\.enabled)
    }

    /// Fetches the server-managed sources and reconciles the local
    /// store; a successful fetch is also what clears any leftover
    /// local imports (backed up first, in the store). Fetch failures
    /// leave every source untouched (a 401 has
    /// already logged out inside `send`, clearing managed sources);
    /// with no session at all, managed sources are cleared because
    /// they belong to an account. Concurrent calls for the same
    /// session share one fetch, and a result fetched for a session
    /// that has since been replaced is never committed.
    func syncAudioSources() async {
        guard isLoggedIn else {
            CustomSourceStore.shared.clearManagedSources()
            return
        }
        let revision = tokenRevision
        if let task = audioSourceSyncTask, audioSourceSyncRevision == revision {
            await task.value
            return
        }
        let task = Task { @MainActor [weak self] in
            guard let self else { return }
            do {
                let items = try await self.audioSources()
                guard self.isLoggedIn, self.tokenRevision == revision else { return }
                CustomSourceStore.shared.syncManagedSources(items.map {
                    CustomSourceStore.ManagedSource(
                        managedID: $0.id, name: $0.name, version: $0.version,
                        script: $0.script,
                        sourceURL: $0.sourceURL.isEmpty ? nil : $0.sourceURL,
                        capabilities: $0.capabilities?.mapValues {
                            CustomSourceStore.ManagedCapability(actions: $0.actions, qualitys: $0.qualitys)
                        })
                })
            } catch {
                // Network, server, or payload failure: keep the local
                // managed sources exactly as they are.
            }
        }
        audioSourceSyncTask = task
        audioSourceSyncRevision = revision
        await task.value
        if audioSourceSyncRevision == revision {
            audioSourceSyncTask = nil
            audioSourceSyncRevision = nil
        }
    }

    /// Reports playback attempts (which source served/failed a song)
    /// for the admin 播放日志. Best-effort by design: logged out,
    /// offline, or a server error all drop the report silently, and
    /// playback never waits on it.
    func submitPlaybackLogs(_ entries: [PlaybackLogEntry]) async {
        guard isLoggedIn, !entries.isEmpty else { return }
        struct Batch: Encodable { let items: [PlaybackLogEntry] }
        guard let body = try? JSONEncoder().encode(Batch(items: Array(entries.prefix(20)))) else { return }
        _ = try? await send("v1/me/playback-logs", method: "POST",
                            body: body, authenticated: true)
    }

    private func decode<T: Decodable>(_ data: Data) throws -> T {
        do { return try JSONDecoder().decode(T.self, from: data) }
        catch { throw ImunAPIError.decoding }
    }

    private func send(_ path: String, query: [URLQueryItem] = [], method: String = "GET",
                      body: Data? = nil, authenticated: Bool = false) async throws -> (Data, HTTPURLResponse) {
        guard let baseURL, var parts = URLComponents(url: baseURL.appendingPathComponent(path),
                                                       resolvingAgainstBaseURL: false) else { throw ImunAPIError.invalidServerURL }
        if !query.isEmpty {
            parts.queryItems = query
            parts.percentEncodedQuery = parts.percentEncodedQuery?.replacingOccurrences(of: "+", with: "%2B")
        }
        guard let url = parts.url else { throw ImunAPIError.invalidServerURL }
        let revision = tokenRevision
        var request = URLRequest(url: url, timeoutInterval: 28)
        request.httpMethod = method
        request.httpBody = body
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        if body != nil { request.setValue("application/json", forHTTPHeaderField: "Content-Type") }
        if authenticated {
            guard let session = loginState else { throw ImunAPIError.unauthorized }
            guard session.expiry > Date() else { logout(); throw ImunAPIError.unauthorized }
            request.setValue("Bearer \(session.token)", forHTTPHeaderField: "Authorization")
        }
        let (data, raw) = try await network.data(for: request)
        try Task.checkCancellation()
        if authenticated && revision != tokenRevision { throw CancellationError() }
        guard let response = raw as? HTTPURLResponse else { throw ImunAPIError.decoding }
        if authenticated && response.statusCode == 401 { logout(); throw ImunAPIError.unauthorized }
        guard (200..<300).contains(response.statusCode) else {
            struct Message: Decodable { let detail: String }
            let fallback = response.statusCode == 429 ? "操作太频繁，请稍后重试" : "请求失败（\(response.statusCode)）"
            throw ImunAPIError.serverStatus(response.statusCode,
                (try? JSONDecoder().decode(Message.self, from: data))?.detail ?? fallback)
        }
        return (data, response)
    }
}

struct ImunPersonalList: Decodable, Identifiable {
    let id: Int
    let title: String
}

extension ImunServerAPI {
    func personalLists() async throws -> [ImunPersonalList] {
        let (data, _) = try await send("v1/me/playlists", authenticated: true)
        return try decode(data)
    }
    func createList(_ title: String) async throws -> ImunPersonalList {
        let (data, _) = try await send("v1/me/playlists", method: "POST",
            body: JSONEncoder().encode(["title": title]), authenticated: true)
        return try decode(data)
    }
    private struct PlaylistWithSongBody: Encodable {
        let title: String
        let song: ImunCatalogItem
    }
    func createList(_ title: String, with song: ImunCatalogItem) async throws -> ImunPersonalList {
        let body = try JSONEncoder().encode(PlaylistWithSongBody(title: title, song: song))
        let (data, _) = try await send("v1/me/playlists/with-song", method: "POST",
            body: body, authenticated: true)
        return try decode(data)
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
        _ = try await send("v1/me/playlists/\(id)/songs", method: "POST",
            body: JSONEncoder().encode(item), authenticated: true)
    }
    func personalSongs(_ id: Int) async throws -> [ImunCatalogItem] {
        let (data, _) = try await send("v1/me/playlists/\(id)/songs", authenticated: true)
        return try decode(data)
    }
}
