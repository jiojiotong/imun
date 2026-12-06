import Foundation

/// Device-local "liked" tracks for songs that come from custom sources.
///
/// Why this exists instead of reusing `AccountStore.likedTrackIDs`:
/// the account liked set is bound to a platform login — `toggleLike`
/// refuses when logged out, the like itself is a platform API call
/// (`NeteaseAPI.likeTrack` → `PlatformMusicAPI.like`), and the next
/// library refresh overwrites the set from the server
/// (`refreshPlatformLibrary`). A song found through a custom source has
/// no platform account to like on: its carrier provider (bodian for
/// Kuwo results, netease as a neutral carrier for Migu) is not the
/// account the user is signed into, so the platform call fails and the
/// optimistic insert rolls back. Such songs could never be "liked" at
/// all, which would make "liked songs keep their cache" dead on arrival.
///
/// So source-only tracks are liked here, on this device only, keyed by
/// the catalog track id (`Track.id`). The set is persisted in
/// UserDefaults, survives logout and account switches, and is never sent
/// to any server. It is also the protection signal for the audio cache:
/// `AudioCache` exempts these track ids from expiry and (until nothing
/// else is left) from size eviction; `AccountStore` consults this set in
/// `isLiked` / `toggleLike`, so the heart button and Control Center show
/// one consistent state.
@MainActor
final class ImunLikedTracks {
    static let shared = ImunLikedTracks()

    private static let legacyStorageKey = "imun.likedTrackIDs"
    private static let scopedStorageKey = "imun.likedTrackIDs.scoped"
    private static let legacyScope = "__legacy_device_likes__"

    /// The currently active account/platform's local likes. The old build
    /// stored one global set, which leaked source-only likes across accounts.
    private(set) var likedTrackIDs: Set<Int> = []
    private var scoped: [String: Set<Int>] = [:]
    private var activeScope = "guest"
    private var legacyWasAssigned = false

    private init() {
        if let data = UserDefaults.standard.data(forKey: Self.scopedStorageKey),
           let stored = try? JSONDecoder().decode([String: [Int]].self, from: data) {
            scoped = stored.mapValues { Set($0) }
            legacyWasAssigned = true
        } else {
            let legacy = Set(UserDefaults.standard.array(forKey: Self.legacyStorageKey) as? [Int] ?? [])
            if !legacy.isEmpty { scoped[Self.legacyScope] = legacy }
        }
    }

    /// Activates a provider/account scope and migrates the one-time legacy
    /// device set to the first scope seen by this build.
    func activate(scope: String) {
        let normalized = scope.isEmpty ? "guest" : scope
        // During an authenticated account switch the profile is briefly nil.
        // Do not consume the legacy device set into a temporary `:pending`
        // scope; wait until the real account scope is known.
        if !legacyWasAssigned, !normalized.hasSuffix(":pending"),
           let legacy = scoped.removeValue(forKey: Self.legacyScope), !legacy.isEmpty {
            scoped[normalized, default: []].formUnion(legacy)
            legacyWasAssigned = true
            UserDefaults.standard.removeObject(forKey: Self.legacyStorageKey)
        }
        activeScope = normalized
        likedTrackIDs = scoped[normalized, default: []]
        save()
        publishCache()
    }

    func isLiked(_ trackID: Int) -> Bool { likedTrackIDs.contains(trackID) }
    func isLiked(_ trackID: Int, scope: String) -> Bool {
        if scope == activeScope { return likedTrackIDs.contains(trackID) }
        return scoped[scope, default: []].contains(trackID)
    }

    /// Toggles the local like. Returns the new state (true = liked).
    @discardableResult
    func toggle(_ trackID: Int) -> Bool {
        let liked: Bool
        if likedTrackIDs.contains(trackID) {
            likedTrackIDs.remove(trackID)
            liked = false
        } else {
            likedTrackIDs.insert(trackID)
            liked = true
        }
        scoped[activeScope] = likedTrackIDs
        save()
        publishCache()
        return liked
    }

    private func save() {
        let encoded = scoped.mapValues { $0.sorted() }
        if let data = try? JSONEncoder().encode(encoded) {
            UserDefaults.standard.set(data, forKey: Self.scopedStorageKey)
        }
    }

    private func publishCache() {
        let ids = likedTrackIDs
        Task { await AudioCache.shared.setProtectedTrackIDs(ids) }
    }
}
