import Foundation

/// Short-lived in-memory cache for a resolved independent-source URL. It
/// removes the source lookup and JS identity-search delay from the next song;
/// the URL is deliberately not persisted because CDN signatures expire.
actor PlaybackSourceWarmCache {
    static let shared = PlaybackSourceWarmCache()
    private static let lifetime: TimeInterval = 240

    private struct Key: Hashable {
        let trackID: Int
        let quality: String
    }

    private struct Entry {
        let source: ResolvedAudioSource
        let expiresAt: Date
    }

    private var entries: [Key: Entry] = [:]

    func put(trackID: Int, quality: String, source: ResolvedAudioSource) {
        trimExpired()
        entries[Key(trackID: trackID, quality: quality)] = Entry(
            source: source, expiresAt: Date().addingTimeInterval(Self.lifetime))
    }

    func take(trackID: Int, quality: String) -> ResolvedAudioSource? {
        let key = Key(trackID: trackID, quality: quality)
        guard let entry = entries.removeValue(forKey: key), entry.expiresAt > Date() else {
            return nil
        }
        return entry.source
    }

    func remove(trackID: Int, quality: String) {
        entries.removeValue(forKey: Key(trackID: trackID, quality: quality))
    }

    private func trimExpired() {
        let now = Date()
        entries = entries.filter { $0.value.expiresAt > now }
    }
}
