import Foundation
#if canImport(Combine)
import Combine
#endif

@MainActor
final class ImunFavoritesStore: ObservableObject {
    static let shared = ImunFavoritesStore()
    @Published private(set) var favorites: [ImunFavorite] = [] {
        didSet { rebuildIdentityIndex() }
    }
    /// Song favorites by normalized title, for identity-level
    /// matching: the same song favorited as its Qishui copy must
    /// light the heart on its NetEase copy (and vice versa), which
    /// the exact provider/kind/id key cannot see. Indexed so a
    /// catalog list's per-row `contains` only compares same-title
    /// rows instead of normalizing every favorite per row.
    private var identityIndex: [String: [ImunFavorite]] = [:]
    @Published private(set) var isLoading = false
    @Published private(set) var errorMessage: String?
    private var snapshot: [String: ImunFavorite] = [:]
    /// In-flight toggle keys, owned by the account revision that
    /// started them: a password change rotates tokenRevision
    /// without clearing this store, and the old defer (remove only
    /// when the revision still matched) leaked the key forever --
    /// that song's heart could never toggle again until restart.
    private var writes: [String: UUID] = [:]
    private var revision = UUID()
    private var loaded = false
    private var refreshTask: Task<Void, Never>?
    private var api: ImunServerAPI { .shared }

    /// Last-known favorites for the signed-in account, persisted
    /// so a cold start without network still shows the library
    /// (and its offline-playable songs) instead of an empty
    /// "还没有收藏". Single-account file: the stored user id must
    /// match the current session to seed, and clear() (logout /
    /// account switch) deletes it.
    private struct FavoritesSnapshot: Codable {
        struct Row: Codable {
            let id: Int
            let kind: String
            let provider: String
            let remoteID: String
            let title: String
            let subtitle: String
            let coverURL: String
            let payload: [String: String]

            init(_ favorite: ImunFavorite) {
                id = favorite.id
                kind = favorite.kind
                provider = favorite.provider
                remoteID = favorite.remoteID
                title = favorite.title
                subtitle = favorite.subtitle
                coverURL = favorite.coverURL
                payload = favorite.payload
            }

            var favorite: ImunFavorite? {
                // ImunFavorite is Decodable with snake_case keys;
                // round-trip through JSON instead of widening its
                // API surface for persistence.
                let object: [String: Any] = [
                    "id": id, "kind": kind, "provider": provider,
                    "remote_id": remoteID, "title": title,
                    "subtitle": subtitle, "cover_url": coverURL,
                    "payload": payload,
                ]
                guard let data = try? JSONSerialization.data(withJSONObject: object)
                else { return nil }
                return try? JSONDecoder().decode(ImunFavorite.self, from: data)
            }
        }

        let userID: Int
        let rows: [Row]
    }

    private static var snapshotFile: URL {
        CodaPaths.applicationSupport.appendingPathComponent("favorites-snapshot.json")
    }

    /// Identity key with the server's id normalization applied:
    /// a catalog copy arriving as "0123" and the stored favorite
    /// reading back as "123" are one song, but keying the
    /// snapshot by the raw item key made `contains` miss and a
    /// toggle add a second copy instead of unliking.
    private nonisolated static func normalizedKey(provider: String, kind: String,
                                      id: String) -> String {
        "\(provider)/\(kind)/\(ImunServerAPI.normalizedRemoteID(provider: provider, id: id))"
    }
    private nonisolated static func normalizedKey(_ item: ImunCatalogItem) -> String {
        normalizedKey(provider: item.provider, kind: item.kind, id: item.id)
    }
    private nonisolated static func normalizedKey(_ favorite: ImunFavorite) -> String {
        normalizedKey(provider: favorite.provider, kind: favorite.kind,
                      id: favorite.remoteID)
    }

    private func seedFromSnapshot() {
        guard loaded == false, favorites.isEmpty,
              let userID = api.userID,
              let data = try? Data(contentsOf: Self.snapshotFile),
              let snapshot = try? JSONDecoder().decode(FavoritesSnapshot.self, from: data),
              snapshot.userID == userID else { return }
        let rows = snapshot.rows.compactMap(\.favorite)
        var seen = Set<String>()
        let unique = rows.filter { seen.insert(Self.normalizedKey($0)).inserted }
        self.snapshot = Dictionary(uniqueKeysWithValues: unique.map { (Self.normalizedKey($0), $0) })
        favorites = unique
        // Seeded rows are display state only: `loaded` stays false
        // so toggle() still waits for a server-confirmed snapshot
        // before destructive writes.
    }

    private func persistSnapshot() {
        guard let userID = api.userID else { return }
        let snapshot = FavoritesSnapshot(
            userID: userID, rows: favorites.map(FavoritesSnapshot.Row.init))
        guard let data = try? JSONEncoder().encode(snapshot) else { return }
        try? FileManager.default.createDirectory(
            at: CodaPaths.applicationSupport, withIntermediateDirectories: true)
        try? data.write(to: Self.snapshotFile, options: .atomic)
    }

    init() {
        seedFromSnapshot()
        // `didSet` does not fire for assignments during init.
        rebuildIdentityIndex()
    }

    private func rebuildIdentityIndex() {
        var index: [String: [ImunFavorite]] = [:]
        for favorite in favorites where favorite.kind == "song" {
            let title = LyricsMatching.normalized(favorite.title)
            if !title.isEmpty { index[title, default: []].append(favorite) }
        }
        identityIndex = index
    }

    /// Whether a catalog song and a favorite row are the same song
    /// under different providers. Strict on purpose, because
    /// `toggle` deletes the matched row: normalized titles must be
    /// equal (version tags included, so Live does not match the
    /// studio cut), a credited artist must be shared, and durations
    /// must agree within five seconds -- or, when either duration
    /// is unknown, the albums must match. Same title by another
    /// artist, or a same-artist recording of a different length,
    /// does not match.
    nonisolated static func sameSongIdentity(_ item: ImunCatalogItem, _ favorite: ImunFavorite) -> Bool {
        guard item.kind == "song", favorite.kind == "song" else { return false }
        let title = LyricsMatching.normalized(item.title)
        guard !title.isEmpty, title == LyricsMatching.normalized(favorite.title) else { return false }
        let artists = artistKeys(item)
        guard !artists.isEmpty, !artists.isDisjoint(with: artistKeys(favorite.item)) else { return false }
        if let mine = item.durationMS, mine > 0,
           let theirs = favorite.item.durationMS, theirs > 0 {
            return abs(mine - theirs) <= 5_000
        }
        let album = LyricsMatching.normalized(item.metadata["album"] ?? "")
        return !album.isEmpty
            && album == LyricsMatching.normalized(favorite.payload["album"] ?? "")
    }

    private nonisolated static func artistKeys(_ item: ImunCatalogItem) -> Set<String> {
        // Explicit credits win over the subtitle, which may be the
        // album name when a song has no credits.
        let credits = item.metadata["artists"] ?? item.metadata["artist"] ?? item.subtitle
        return Set(ImunCatalogItem.splitArtists(credits)
            .flatMap { $0.components(separatedBy: CharacterSet(charactersIn: ",，;；")) }
            .map(LyricsMatching.normalized)
            .filter { !$0.isEmpty })
    }

    /// Favorite rows naming the same song as `item` under another
    /// provider's identity (exact-key row excluded by the caller).
    private func identityMatches(_ item: ImunCatalogItem) -> [ImunFavorite] {
        guard item.kind == "song" else { return [] }
        return (identityIndex[LyricsMatching.normalized(item.title)] ?? [])
            .filter { Self.normalizedKey($0) != Self.normalizedKey(item) && Self.sameSongIdentity(item, $0) }
    }

    func clear() {
        revision = UUID()
        refreshTask?.cancel()
        refreshTask = nil
        isLoading = false
        loaded = false
        writes.removeAll()
        snapshot.removeAll()
        favorites = []
        errorMessage = nil
        try? FileManager.default.removeItem(at: Self.snapshotFile)
    }

    func refresh() async {
        guard api.isLoggedIn else { clear(); return }
        seedFromSnapshot()
        if let refreshTask { await refreshTask.value; return }
        let id = UUID()
        revision = id
        let account = api.tokenRevision
        isLoading = true
        let task = Task { @MainActor [weak self] in
            guard let self else { return }
            defer {
                if self.revision == id {
                    self.refreshTask = nil
                    self.isLoading = false
                }
            }
            do {
                let rows = try await self.api.favorites()
                guard self.revision == id, self.api.tokenRevision == account else { return }
                var seen = Set<String>()
                let unique = rows.filter { seen.insert(Self.normalizedKey($0)).inserted }
                self.snapshot = Dictionary(uniqueKeysWithValues: unique.map { (Self.normalizedKey($0), $0) })
                self.favorites = unique
                self.persistSnapshot()
                self.loaded = true
                self.errorMessage = nil
                AccountStore.shared.imunFavoritesChanged()
            } catch {
                if self.revision == id && self.api.tokenRevision == account {
                    self.errorMessage = error.localizedDescription
                }
            }
        }
        refreshTask = task
        await task.value
    }

    /// A missing key is not the same as a confirmed non-favorite while the
    /// initial snapshot is still loading. Callers must disable destructive UI
    /// until this becomes true.
    var isReady: Bool { loaded && refreshTask == nil }
    func contains(_ item: ImunCatalogItem) -> Bool {
        snapshot[Self.normalizedKey(item)] != nil || !identityMatches(item).isEmpty
    }

    /// Remove rows the server has confirmed gone from the local
    /// snapshot/list and persist, without touching anything else.
    private func dropLocalFavorites(_ rows: [ImunFavorite]) {
        let keys = Set(rows.map { Self.normalizedKey($0) })
        for key in keys { snapshot[key] = nil }
        favorites.removeAll { keys.contains(Self.normalizedKey($0)) }
        persistSnapshot()
        AccountStore.shared.imunFavoritesChanged()
    }

    func toggle(_ item: ImunCatalogItem) async throws {
        guard api.isLoggedIn else { throw ImunAPIError.unauthorized }
        if !isReady {
            await refresh()
            if !isReady {
                throw ImunAPIError.server(errorMessage ?? "收藏还在加载，请稍后再试")
            }
        }
        let account = api.tokenRevision
        let itemKey = Self.normalizedKey(item)
        // A concurrent toggle of the same song is not a success:
        // silently returning let the caller toast/act as if the
        // heart had flipped when nothing was written.
        guard writes[itemKey] == nil else {
            throw ImunAPIError.server("收藏正在更新，请稍后再试")
        }
        writes[itemKey] = account
        // Rows this toggle ends up removing (the exact row, or
        // same-song rows under other providers) join the write set
        // so a concurrent toggle of another copy cannot race them.
        var writeKeys = [itemKey]
        defer {
            for key in writeKeys where writes[key] == account {
                writes[key] = nil
            }
        }
        if !loaded { await refresh() }
        guard account == api.tokenRevision else { throw CancellationError() }
        guard loaded else { throw ImunAPIError.server(errorMessage ?? "暂时无法加载收藏") }
        // The heart is identity-level, so unliking must remove the
        // row(s) that lit it: the exact row when there is one,
        // otherwise every same-song row under another provider.
        // Adding a second copy instead would leave the heart lit
        // and the song impossible to unlike from this copy.
        let removals = snapshot[itemKey].map { [$0] } ?? identityMatches(item)
        for row in removals where Self.normalizedKey(row) != itemKey {
            let key = Self.normalizedKey(row)
            guard writes[key] == nil else {
                throw ImunAPIError.server("收藏正在更新，请稍后再试")
            }
            writes[key] = account
            writeKeys.append(key)
        }
        let added: ImunFavorite?
        if !removals.isEmpty {
            // Identity unliking deletes several rows one by one.
            // A failure part-way used to leave the earlier rows
            // deleted on the server but still shown locally (heart
            // lit, retry then hit 404 on the first row and stopped
            // before the rest). Track what actually landed,
            // reconcile locally, refresh, and only then report.
            var removed: [ImunFavorite] = []
            var sawMissing = false
            for previous in removals {
                do {
                    try await api.removeFavorite(id: previous.id)
                    removed.append(previous)
                } catch ImunAPIError.serverStatus(404, _) {
                    // Already gone (another device): count it as
                    // removed and keep going with the remaining
                    // rows, but refresh afterwards -- a replacement
                    // favorite added by that device has a new id
                    // and must not be deleted or hidden by us.
                    sawMissing = true
                    removed.append(previous)
                } catch {
                    guard account == api.tokenRevision else {
                        throw CancellationError()
                    }
                    if !removed.isEmpty {
                        dropLocalFavorites(removed)
                        revision = UUID()
                        refreshTask?.cancel(); refreshTask = nil
                        isLoading = false
                        await refresh()
                    }
                    throw error
                }
            }
            if sawMissing {
                guard account == api.tokenRevision else {
                    throw CancellationError()
                }
                dropLocalFavorites(removed)
                revision = UUID()
                refreshTask?.cancel(); refreshTask = nil
                isLoading = false
                await refresh()
                return
            }
            added = nil
        } else {
            added = try await api.addFavorite(item)
        }
        guard account == api.tokenRevision else { throw CancellationError() }
        // A response started before this write may no longer describe the library.
        revision = UUID()
        refreshTask?.cancel()
        refreshTask = nil
        isLoading = false
        let removalKeys = Set(removals.map { Self.normalizedKey($0) })
        for key in removalKeys { snapshot[key] = nil }
        if let added { snapshot[Self.normalizedKey(added)] = added }
        var next = favorites.filter { Self.normalizedKey($0) != itemKey && !removalKeys.contains(Self.normalizedKey($0)) }
        if let added { next.insert(added, at: 0) }
        favorites = next
        persistSnapshot()
        errorMessage = nil
        AccountStore.shared.imunFavoritesChanged()
    }
}
