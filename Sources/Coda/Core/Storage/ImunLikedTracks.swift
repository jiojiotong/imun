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

    private static let storageKey = "imun.likedTrackIDs"

    private(set) var likedTrackIDs: Set<Int> {
        didSet { save() }
    }

    private init() {
        let stored = UserDefaults.standard.array(forKey: Self.storageKey) as? [Int] ?? []
        likedTrackIDs = Set(stored)
    }

    func isLiked(_ trackID: Int) -> Bool {
        likedTrackIDs.contains(trackID)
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
        // Keep the cache's exemption set current. The task reads the set
        // fresh at execution time, so a burst of toggles still ends on the
        // latest set (MainActor tasks run in creation order).
        Task { await AudioCache.shared.setProtectedTrackIDs(ImunLikedTracks.shared.likedTrackIDs) }
        return liked
    }

    private func save() {
        UserDefaults.standard.set(likedTrackIDs.sorted(), forKey: Self.storageKey)
    }
}
