import Foundation

/// Last-known home catalog (mode tiles, recommendation shelves,
/// opened playlist songs) persisted per imun account, so a cold
/// start without network shows the previous catalog -- covers
/// from ImageCache, songs playable from the offline cache --
/// instead of three error rows and a spinner. The in-memory
/// catalog cache in ImunServerAPI only ever covered one launch.
///
/// Scope is the imun user id (or "guest"): a different account
/// never seeds from the previous account's snapshot, and
/// AccountStore clears the store on session change (login,
/// logout, account switch), so a snapshot only outlives the
/// session that produced it across cold starts of that account.
// MainActor: `currentScope` reads the session from the
// MainActor-isolated ImunServerAPI, and every caller (the catalog
// views, AccountStore) is already on the main actor. The scope
// parameters deliberately have no `= currentScope` default: a
// default-argument expression is a nonisolated context and cannot
// reference the isolated property.
@MainActor
enum ImunCatalogSnapshotStore {
    private struct Snapshot: Codable, Equatable, Sendable {
        var modes: [Mode] = []
        var shelves: [String: [ImunCatalogItem]] = [:]
        var playlists: [String: [ImunCatalogItem]] = [:]

        struct Mode: Codable, Equatable, Sendable {
            let id: String
            let title: String
        }
    }

    /// Decoded snapshot per scope, kept for the launch. Every
    /// seed and every save used to re-read and re-decode the
    /// whole file (up to 12 playlists of 500 items plus the
    /// shelves) synchronously on the main actor -- the home page
    /// alone did it four times on appear and again per section
    /// as each load landed, hitching scroll and playback UI.
    private static var cache: [String: Snapshot] = [:]
    /// Encode + atomic write run here, in submission order, off
    /// the main actor. A clear enqueues behind pending writes,
    /// so a snapshot saved just before an account switch cannot
    /// land after the clear and resurrect the old catalog.
    private static let writeQueue = DispatchQueue(
        label: "top.anyther.imun.catalog-snapshot", qos: .utility)

    /// Bounds: shelves are tens of items; playlists keep the most
    /// recent handful so the file cannot grow with browsing.
    private static let maximumPlaylists = 12
    private static let maximumItemsPerList = 500

    static var currentScope: String {
        ImunServerAPI.shared.userID.map { "imun:\($0)" } ?? "guest"
    }

    private static var directory: URL {
        CodaPaths.applicationSupport.appendingPathComponent("catalog-snapshot", isDirectory: true)
    }

    private static func file(scope: String) -> URL {
        directory.appendingPathComponent(OfflineMetadataStore.key(scope) + ".json")
    }

    private static func load(scope: String) -> Snapshot {
        if let cached = cache[scope] { return cached }
        let snapshot: Snapshot
        if let data = try? Data(contentsOf: file(scope: scope)),
           let decoded = try? JSONDecoder().decode(Snapshot.self, from: data) {
            snapshot = decoded
        } else {
            snapshot = Snapshot()
        }
        cache[scope] = snapshot
        return snapshot
    }

    private static func save(_ snapshot: Snapshot, scope: String) {
        var snapshot = snapshot
        if snapshot.playlists.count > maximumPlaylists {
            // Dictionary order is not recency; keep an arbitrary
            // bounded subset rather than growing without limit.
            // The just-saved playlist is reinserted by the caller
            // after trimming via savePlaylist's own bound below.
            snapshot.playlists = Dictionary(
                uniqueKeysWithValues: Array(snapshot.playlists.prefix(maximumPlaylists)))
        }
        // A refresh that changed nothing rewrote the whole file
        // on the main actor every time; the common case is the
        // same shelf landing again.
        guard cache[scope] != snapshot else { return }
        cache[scope] = snapshot
        let directoryURL = directory
        let fileURL = file(scope: scope)
        writeQueue.async {
            guard let data = try? JSONEncoder().encode(snapshot) else { return }
            try? FileManager.default.createDirectory(
                at: directoryURL, withIntermediateDirectories: true)
            try? data.write(to: fileURL, options: .atomic)
        }
    }

    static func modes(scope: String) -> [ImunServerAPI.Mode] {
        load(scope: scope).modes.map { .init(id: $0.id, title: $0.title) }
    }

    static func saveModes(_ modes: [ImunServerAPI.Mode], scope: String) {
        guard !modes.isEmpty else { return }
        var snapshot = load(scope: scope)
        snapshot.modes = modes.map { .init(id: $0.id, title: $0.title) }
        save(snapshot, scope: scope)
    }

    static func shelf(provider: String, scope: String) -> [ImunCatalogItem] {
        load(scope: scope).shelves[provider] ?? []
    }

    static func saveShelf(_ items: [ImunCatalogItem], provider: String,
                          scope: String) {
        guard !items.isEmpty else { return }
        var snapshot = load(scope: scope)
        snapshot.shelves[provider] = Array(items.prefix(maximumItemsPerList))
        save(snapshot, scope: scope)
    }

    static func playlist(key: String, scope: String) -> [ImunCatalogItem] {
        load(scope: scope).playlists[key] ?? []
    }

    static func savePlaylist(_ items: [ImunCatalogItem], key: String,
                             scope: String) {
        guard !items.isEmpty else { return }
        var snapshot = load(scope: scope)
        if snapshot.playlists.count >= maximumPlaylists,
           snapshot.playlists[key] == nil,
           let evict = snapshot.playlists.keys.first {
            snapshot.playlists[evict] = nil
        }
        snapshot.playlists[key] = Array(items.prefix(maximumItemsPerList))
        save(snapshot, scope: scope)
    }

    /// Login, logout and account switch: the next account must not
    /// inherit this catalog, on disk or seeded into a view.
    static func clearAll() {
        cache.removeAll()
        let directoryURL = directory
        writeQueue.async {
            try? FileManager.default.removeItem(at: directoryURL)
        }
    }
}
