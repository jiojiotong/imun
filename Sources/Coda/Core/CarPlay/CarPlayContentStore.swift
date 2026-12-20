// CarPlayContentStore.swift — CarPlay data loading layer.
// Pure data logic with no CarPlay framework dependencies, so it can be unit tested standalone.

#if os(iOS)
import Foundation

/// Backs the CarPlay templates with playlist / toplist / track data.
/// Track lists and discovery data have a short TTL; local playback remains shared with the phone.
@MainActor
final class CarPlayContentStore {

    // MARK: - Cached data

    private(set) var recommendPlaylists: [PlaylistSummary] = []
    private(set) var highQualityPlaylists: [PlaylistSummary] = []
    private(set) var hotPlaylists: [PlaylistSummary] = []
    private(set) var officialPlaylists: [PlaylistSummary] = []
    private(set) var chinesePlaylists: [PlaylistSummary] = []
    private(set) var toplists: [ToplistItem] = []
    private(set) var dailyTracks: [Track] = []
    private(set) var recentsTracks: [Track] = []
    private(set) var cloudTracks: [Track] = []
    private(set) var radarPlaylists: [CarPlayRadarPlaylist] = []
    private(set) var newAlbums: [AlbumSummary] = []
    private(set) var topArtists: [ArtistSummary] = []

    // MARK: - TTL management

    /// Cache lifetime in seconds.
    private let ttl: TimeInterval

    private var recommendFetchedAt: Date = .distantPast
    private var curatedFetchedAt: Date = .distantPast
    private var officialFetchedAt: Date = .distantPast
    private var chineseFetchedAt: Date = .distantPast
    private var toplistsFetchedAt: Date = .distantPast
    private var radarFetchedAt: Date = .distantPast
    private var albumsFetchedAt: Date = .distantPast
    private var artistsFetchedAt: Date = .distantPast
    private var dailyFetchedAt: Date = .distantPast
    private var recentsFetchedAt: Date = .distantPast
    private var cloudFetchedAt: Date = .distantPast
    private let resolveTracks: (PlayContext) async throws -> [Track]
    private let isOnline: @MainActor () -> Bool
    /// Whose personal buckets (recommend/daily/recents/cloud/radar)
    /// are cached. A TTL hit for a different account -- or for the
    /// logged-out state -- must not serve the previous account's
    /// lists; the buckets are dropped when the fingerprint changes.
    private var personalFingerprint: String?
    private var personalLoggedIn: Bool?

    private func invalidatePersonalBucketsIfAccountChanged(loggedIn: Bool) {
        let fingerprint = loggedIn ? NeteaseClient.shared.authenticationFingerprint : nil
        guard personalLoggedIn != nil,
              personalLoggedIn != loggedIn || personalFingerprint != fingerprint
        else {
            personalLoggedIn = loggedIn
            personalFingerprint = fingerprint
            return
        }
        recommendPlaylists = []; recommendFetchedAt = .distantPast
        dailyTracks = []; dailyFetchedAt = .distantPast
        recentsTracks = []; recentsFetchedAt = .distantPast
        cloudTracks = []; cloudFetchedAt = .distantPast
        radarPlaylists = []; radarFetchedAt = .distantPast
        personalLoggedIn = loggedIn
        personalFingerprint = fingerprint
    }

    /// Fresh means fetched within the TTL *in the past*. A
    /// fetched-at in the future (clock set back after a fetch)
    /// made the age negative, which counted as fresh until wall
    /// time caught up -- potentially hours of stale lists.
    private func isFresh(_ fetchedAt: Date) -> Bool {
        let age = Date().timeIntervalSince(fetchedAt)
        return age >= 0 && age < ttl
    }

    /// Custom TTL constructor (defaults to 5 minutes; tests can pass a shorter value).
    init(ttl: TimeInterval = 300,
         resolveTracks: @escaping (PlayContext) async throws -> [Track] = { try await PlayerService.shared.resolve($0)?.tracks ?? [] },
         isOnline: @escaping @MainActor () -> Bool = { DownloadManager.shared.network.connected }) {
        self.ttl = ttl
        self.resolveTracks = resolveTracks
        self.isOnline = isOnline
    }

    /// A reload works on its own snapshot, retaining TTLs across network changes.
    func copyForReload() -> CarPlayContentStore {
        let copy = CarPlayContentStore(ttl: ttl, resolveTracks: resolveTracks, isOnline: isOnline)
        copy.recommendPlaylists = recommendPlaylists
        copy.highQualityPlaylists = highQualityPlaylists
        copy.hotPlaylists = hotPlaylists
        copy.officialPlaylists = officialPlaylists
        copy.chinesePlaylists = chinesePlaylists
        copy.toplists = toplists
        copy.dailyTracks = dailyTracks
        copy.recentsTracks = recentsTracks
        copy.cloudTracks = cloudTracks
        copy.radarPlaylists = radarPlaylists
        copy.newAlbums = newAlbums
        copy.topArtists = topArtists
        copy.recommendFetchedAt = recommendFetchedAt
        copy.curatedFetchedAt = curatedFetchedAt
        copy.officialFetchedAt = officialFetchedAt
        copy.chineseFetchedAt = chineseFetchedAt
        copy.toplistsFetchedAt = toplistsFetchedAt
        copy.radarFetchedAt = radarFetchedAt
        copy.albumsFetchedAt = albumsFetchedAt
        copy.artistsFetchedAt = artistsFetchedAt
        copy.dailyFetchedAt = dailyFetchedAt
        copy.recentsFetchedAt = recentsFetchedAt
        copy.cloudFetchedAt = cloudFetchedAt
        copy.personalFingerprint = personalFingerprint
        copy.personalLoggedIn = personalLoggedIn
        return copy
    }

    // MARK: - Recommend

    /// Loads the Recommend tab's playlists. Login-aware behavior mirrors
    /// `HomeViewModel.fetchRecommendPlaylists` exactly so the two stay in sync.
    func fetchRecommendPlaylists(loggedIn: Bool, force: Bool = false) async {
        invalidatePersonalBucketsIfAccountChanged(loggedIn: loggedIn)
        // TTL check
        if !force, isFresh(recommendFetchedAt) { return }

        // A transient failure keeps the previous list instead of
        // blanking the tab; only a successful (possibly empty)
        // response replaces it and restarts the TTL.
        if loggedIn {
            let authentication = NeteaseClient.shared.authenticationFingerprint
            async let recommend = try? NeteaseAPI.recommendResource()
            async let personalized = try? NeteaseAPI.personalizedPlaylists(limit: 30)
            let head = await recommend
            let tail = await personalized
            guard head != nil || tail != nil else { return }
            // The account may have switched mid-fetch; the next
            // personal fetch invalidates the buckets, but this
            // assignment would still serve the old account's list
            // to whoever reads it first.
            guard authentication == NeteaseClient.shared.authenticationFingerprint else { return }
            // One half failing used to replace a complete list
            // with the surviving half and restart the TTL, so the
            // missing half stayed missing for five minutes. Keep
            // a complete previous list; with nothing previous,
            // show the partial half but leave the TTL expired so
            // the next load retries for the whole list.
            if (head == nil) != (tail == nil), !recommendPlaylists.isEmpty {
                return
            }
            var seen = Set<Int>()
            recommendPlaylists = ((head ?? []) + (tail ?? []))
                .filter { seen.insert($0.id).inserted }
            if (head == nil) != (tail == nil) { return }
        } else {
            guard let fresh = try? await NeteaseAPI.personalizedPlaylists(limit: 30)
            else { return }
            recommendPlaylists = fresh
        }
        recommendFetchedAt = Date()
    }

    // MARK: - Curated

    /// Loads the Curated tab's two main buckets: high-quality and hot playlists.
    func fetchCuratedPlaylists(force: Bool = false) async {
        if !force, isFresh(curatedFetchedAt) { return }

        async let hq = try? NeteaseAPI.highQualityPlaylists(limit: 50)
        async let hot = try? NeteaseAPI.topPlaylists(category: "全部", limit: 50)
        let freshHQ = await hq
        let freshHot = await hot
        if let freshHQ { highQualityPlaylists = freshHQ.playlists }
        if let freshHot { hotPlaylists = freshHot.playlists }
        // One half succeeding used to renew the TTL for both, so a
        // failing half's stale list was served for another window
        // on every reload (same trap recommend already avoids).
        // Empty results from a successful fetch are cached too,
        // like daily/recents/cloud: the non-empty TTL guards made
        // legitimately empty buckets refetch on every reload.
        if freshHQ != nil, freshHot != nil { curatedFetchedAt = Date() }
    }

    // MARK: - Curated sub-categories (mirror App's explore categories)

    /// Official playlists — backs the "Official" chip in the App's Curated tab.
    func fetchOfficialPlaylists(force: Bool = false) async {
        if !force, isFresh(officialFetchedAt) { return }
        guard let fresh = try? await NeteaseAPI.topPlaylists(category: "官方", limit: 30)
        else { return }
        officialPlaylists = fresh.playlists
        officialFetchedAt = Date()
    }

    /// Chinese playlists — backs the "Chinese" chip in the App's Curated tab.
    func fetchChinesePlaylists(force: Bool = false) async {
        if !force, isFresh(chineseFetchedAt) { return }
        guard let fresh = try? await NeteaseAPI.topPlaylists(category: "华语", limit: 30)
        else { return }
        chinesePlaylists = fresh.playlists
        chineseFetchedAt = Date()
    }

    // MARK: - Toplists

    /// Loads the toplist (chart) list.
    func fetchToplists(force: Bool = false) async {
        if !force, isFresh(toplistsFetchedAt) { return }

        guard let fresh = try? await NeteaseAPI.toplists() else { return }
        toplists = fresh
        toplistsFetchedAt = Date()
    }

    // MARK: - Daily recommend

    /// Loads the daily-recommend tracks. Login-only — logged-out callers get an
    /// empty array right away so we don't waste a request on a guaranteed 401.
    func fetchDailyTracks(loggedIn: Bool, force: Bool = false) async {
        invalidatePersonalBucketsIfAccountChanged(loggedIn: loggedIn)
        guard loggedIn else { dailyTracks = []; dailyFetchedAt = .distantPast; return }
        if !force, isFresh(dailyFetchedAt) { return }
        let online = isOnline()
        let authentication = NeteaseClient.shared.authenticationFingerprint
        if let tracks = try? await resolveTracks(.daily), !Task.isCancelled,
           authentication == NeteaseClient.shared.authenticationFingerprint {
            dailyTracks = tracks
            if online && isOnline() { dailyFetchedAt = Date() }
        }
    }

    // MARK: - Recently played

    /// Loads the all-time recently-played tracks. We unwrap `.song` on each
    /// `PlayRecordItem` so callers get a plain `[Track]`.
    func fetchRecentsTracks(loggedIn: Bool, force: Bool = false) async {
        invalidatePersonalBucketsIfAccountChanged(loggedIn: loggedIn)
        guard loggedIn else { recentsTracks = []; recentsFetchedAt = .distantPast; return }
        if !force, isFresh(recentsFetchedAt) { return }
        let online = isOnline()
        let authentication = NeteaseClient.shared.authenticationFingerprint
        if let tracks = try? await resolveTracks(.recents), !Task.isCancelled,
           authentication == NeteaseClient.shared.authenticationFingerprint {
            recentsTracks = tracks
            if online && isOnline() { recentsFetchedAt = Date() }
        }
    }

    // MARK: - Cloud disk

    /// Uses the same cloud track metadata and local fallback as phone playback.
    func fetchCloudTracks(loggedIn: Bool, force: Bool = false) async {
        invalidatePersonalBucketsIfAccountChanged(loggedIn: loggedIn)
        guard loggedIn else { cloudTracks = []; cloudFetchedAt = .distantPast; return }
        if !force, isFresh(cloudFetchedAt) { return }
        let online = isOnline()
        let authentication = NeteaseClient.shared.authenticationFingerprint
        if let tracks = try? await resolveTracks(.cloud), !Task.isCancelled,
           authentication == NeteaseClient.shared.authenticationFingerprint {
            cloudTracks = tracks
            if online && isOnline() { cloudFetchedAt = Date() }
        }
    }

    // MARK: - Radar playlists

    /// Uses the same official radar family and live metadata as the homepage (login-only).
    func fetchRadarPlaylists(loggedIn: Bool, force: Bool = false) async {
        invalidatePersonalBucketsIfAccountChanged(loggedIn: loggedIn)
        guard loggedIn else { radarPlaylists = []; radarFetchedAt = .distantPast; return }
        if !force, isFresh(radarFetchedAt) { return }
        let authentication = NeteaseClient.shared.authenticationFingerprint
        do {
            let fresh = try await NeteaseAPI.radarPlaylists()
            guard !Task.isCancelled, authentication == NeteaseClient.shared.authenticationFingerprint else { return }
            radarPlaylists = fresh
            radarFetchedAt = Date()
        } catch {
            // Preserve the last complete source snapshot when the module is unavailable.
        }
    }

    // MARK: - New albums

    /// Loads the latest albums (first 20).
    func fetchNewAlbums(force: Bool = false) async {
        if !force, isFresh(albumsFetchedAt) { return }
        guard let fresh = try? await NeteaseAPI.newAlbums(limit: 20) else { return }
        newAlbums = fresh
        albumsFetchedAt = Date()
    }

    // MARK: - Top artists

    /// Loads the trending artists and picks 6 at random. We shuffle so the
    /// lineup changes between sessions, matching the App's HomeView which does
    /// the same — otherwise the same faces show up every time the user opens CarPlay.
    func fetchTopArtists(force: Bool = false) async {
        if !force, isFresh(artistsFetchedAt) { return }
        guard let artists = try? await NeteaseAPI.topArtists() else { return }
        var seen = Set<Int>()
        topArtists = Array(artists.shuffled()
            .filter { seen.insert($0.id).inserted }.prefix(6))
        artistsFetchedAt = Date()
    }

    // MARK: - Playlist detail

    /// Fetches the full track list for a playlist (with pagination baked into
    /// `PlayerService.resolve`, so we just hand off to it).
    func fetchPlaylistTracks(id: Int, name: String) async -> [Track] {
        guard let resolved = try? await PlayerService.shared.resolve(
            .playlist(id: id, name: name)
        ) else { return [] }
        return resolved.tracks
    }
}
#endif
