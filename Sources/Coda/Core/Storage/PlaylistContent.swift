import Combine
import Foundation

@MainActor
final class PlaylistContent: ObservableObject {
    let playlistID: Int
    @Published var detail: PlaylistDetail?
    @Published var tracks: [Track] = [] {
        didSet { recomputeOrdered() }
    }
    @Published var sortOrder: PlaylistTrackSort = .addedNewestFirst {
        didSet {
            // The sort choice is a reading preference, not a
            // per-visit state: reopening any playlist used to
            // silently revert to newest-first.
            defaults.set(sortOrder.rawValue,
                         forKey: Self.sortOrderDefaultsKey)
            recomputeOrdered()
        }
    }
    private(set) var orderedTracks: [Track] = []
    /// Cached filter result. `filteredTracks` was a computed
    /// property re-running localizedStandardContains over the
    /// whole playlist on every body pass (header, rows, status
    /// and play-all each asked separately).
    private(set) var filteredTracks: [Track] = []
    nonisolated static let sortOrderDefaultsKey = "playlist.trackSortOrder"

    private func recomputeOrdered() {
        orderedTracks = sortOrder.sorted(tracks)
        recomputeFiltered()
    }

    private func recomputeFiltered() {
        let query = filter.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !query.isEmpty else { filteredTracks = orderedTracks; return }
        filteredTracks = orderedTracks.filter {
            $0.name.localizedStandardContains(query)
                || $0.artistNames.localizedStandardContains(query)
                || $0.album.name.localizedStandardContains(query)
        }
    }
    @Published var privileges: [Int: TrackPrivilege] = [:]
    @Published var isLoading = true
    @Published var isLoadingMore = false
    @Published var errorMessage: String?
    @Published var filter = "" {
        didSet { if filter != oldValue { recomputeFiltered() } }
    }
    private(set) var loadedScope: String?
    private var reducedRecommendationIDs: Set<Int> = []
    private var recommendationReplacements: [Int: Track] = [:]
    private var removedTrackIDs: Set<Int> = []
    private var loadGeneration = 0
    private let detailLoader: (Int) async throws -> NeteaseAPI.PlaylistDetailResponse
    private let tracksLoader: ([Int]) async throws -> NeteaseAPI.SongDetailResponse
    private let snapshots: PlaylistSnapshotStore?
    private let accountScope: @MainActor () -> String?
    private let defaults: UserDefaults

    init(playlistID: Int,
         snapshots: PlaylistSnapshotStore? = .shared,
         accountScope: @escaping @MainActor () -> String? = { AccountStore.shared.offlineScope },
         detailLoader: @escaping (Int) async throws -> NeteaseAPI.PlaylistDetailResponse = { try await NeteaseAPI.playlistDetail(id: $0) },
         tracksLoader: @escaping ([Int]) async throws -> NeteaseAPI.SongDetailResponse = { try await NeteaseAPI.songDetails(ids: $0) },
         defaults: UserDefaults = .standard) {
        self.playlistID = playlistID
        self.detailLoader = detailLoader
        self.tracksLoader = tracksLoader
        self.snapshots = snapshots
        self.accountScope = accountScope
        self.defaults = defaults
        if let raw = defaults.string(forKey: Self.sortOrderDefaultsKey),
           let restored = PlaylistTrackSort(rawValue: raw) {
            sortOrder = restored
        }
    }

    var canDownloadAll: Bool {
        guard MusicProviderContext.shared.current.supportsDownloads, let detail, !isLoading, !isLoadingMore, !tracks.isEmpty else { return false }
        return detail.trackIds.count == detail.trackCount && Set(tracks.map(\.id)) == Set(detail.trackIds.map(\.id))
    }

    func load(allowNetwork: Bool = true, summary: PlaylistSummary? = nil, background: Bool = false) async {
        loadGeneration += 1
        let generation = loadGeneration
        let scope = accountScope()
        if loadedScope != scope {
            detail = nil
            tracks = []
            privileges = [:]
            reducedRecommendationIDs = []
            recommendationReplacements = [:]
            loadedScope = scope
        }
        removedTrackIDs = []
        isLoading = tracks.isEmpty
        isLoadingMore = false
        errorMessage = nil
        defer { if generation == loadGeneration { isLoading = false; isLoadingMore = false } }
        // Without an account scope (the profile is still loading, or failed to)
        // there is no snapshot to read or write; the network still answers.
        if let scope, let snapshots, let saved = await snapshots.load(id: playlistID, scope: scope) {
            guard valid(generation, scope: scope) else { return }
            let saved = applyingRecommendations(to: saved)
            detail = saved.detail
            tracks = saved.detail.tracks
            privileges = saved.privileges
            isLoading = false
            if background, !saved.needsBackgroundRefresh(summary: summary) { return }
        }
        guard valid(generation, scope: scope) else { return }
        if detail == nil, let summary { detail = PlaylistDetail(summary: summary) }
        guard allowNetwork else { return }
        var token: UUID?
        if let scope, let snapshots {
            token = await snapshots.beginRefresh(id: playlistID, scope: scope, background: background)
            if token == nil { return }
        }
        defer {
            if let snapshots, let scope, let token {
                Task { await snapshots.finishRefresh(id: playlistID, scope: scope, token: token) }
            }
        }
        do {
            let response = try await detailLoader(playlistID)
            guard await current(generation, scope: scope, token: token, background: background) else { return }
            var loaded = response.playlist
            // Some responses include songs but omit membership IDs. Preserve
            // that order without treating a partial response as a complete list.
            if loaded.trackIds.isEmpty, !loaded.tracks.isEmpty {
                loaded.trackIds = loaded.tracks.map { TrackIDRef(id: $0.id) }
            }
            loaded = applyingRecommendations(to: .init(detail: loaded, privileges: [:])).detail
            // A truncated membership response cannot remove the tail of a saved list.
            if loaded.trackIds.count < loaded.trackCount, !tracks.isEmpty {
                errorMessage = String(localized: "歌单数据不完整，请重试")
                return
            }
            if !removedTrackIDs.isEmpty {
                loaded.tracks.removeAll { removedTrackIDs.contains($0.id) }
                loaded.trackIds.removeAll { removedTrackIDs.contains($0.id) }
                loaded.trackCount = loaded.trackIds.count
            }
            let known = Dictionary((tracks + loaded.tracks).map { ($0.id, $0) }, uniquingKeysWith: { _, new in new })
            loaded.tracks = loaded.trackIds.compactMap { known[$0.id] }
            detail = loaded
            tracks = loaded.tracks.filter { !reducedRecommendationIDs.contains($0.id) }
            let ids = Set(loaded.trackIds.map(\.id))
            merge(privileges: response.privileges, retaining: ids)
            isLoading = false
            // No snapshot save here: loadRemainingTracks saves
            // once at the end. Saving the whole (growing) list
            // before the first remaining chunk -- and again
            // after every chunk -- serialized a full encode +
            // atomic write between each 500-song fetch.
            try await loadRemainingTracks(generation: generation, scope: scope, token: token, background: background)
        } catch {
            guard await current(generation, scope: scope, token: token, background: background) else { return }
            errorMessage = error is OfflineAudioError
                ? String(localized: "无法加载歌单，请重试") : error.localizedDescription
        }
    }

    private func loadRemainingTracks(generation: Int, scope: String?, token: UUID?, background: Bool) async throws {
        guard let detail, tracks.count < detail.trackIds.count else {
            await save(scope: scope, token: token)
            return
        }
        isLoadingMore = true
        let loadedIDs = Set(tracks.map(\.id))
        let remaining = detail.trackIds.map(\.id).filter { !loadedIDs.contains($0) && !reducedRecommendationIDs.contains($0) }
        let chunks = stride(from: 0, to: remaining.count, by: 500)
            .map { Array(remaining.dropFirst($0).prefix(500)) }
        guard !chunks.isEmpty else {
            await save(scope: scope, token: token)
            return
        }
        // The remaining ids are all known up front, so the
        // 500-song chunks are independent: fetch four at a time
        // instead of serially (a 5,000-song playlist paid ten
        // round trips back to back, plus a full snapshot save
        // between each). Chunks apply in arrival order -- the
        // rebuild below re-orders by trackIds either way -- and
        // a failed chunk does not discard the ones that landed:
        // they persist, and only the missing ids refetch next
        // time (the interrupted-sync contract).
        var firstError: Error?
        var superseded = false
        await withTaskGroup(of: Result<NeteaseAPI.SongDetailResponse, Error>.self) { group in
            var next = 0
            func enqueue() {
                guard next < chunks.count else { return }
                let chunk = chunks[next]
                next += 1
                group.addTask { @MainActor [tracksLoader] in
                    do { return .success(try await tracksLoader(chunk)) }
                    catch { return .failure(error) }
                }
            }
            for _ in 0..<min(4, chunks.count) { enqueue() }
            for await result in group {
                guard await current(generation, scope: scope, token: token, background: background) else {
                    superseded = true
                    group.cancelAll()
                    continue
                }
                enqueue()
                switch result {
                case .success(let response):
                    let known = Dictionary((tracks + response.songs).map { ($0.id, $0) }, uniquingKeysWith: { _, new in new })
                    tracks = (self.detail?.trackIds ?? []).compactMap { known[$0.id] }
                        .filter { !reducedRecommendationIDs.contains($0.id) && !removedTrackIDs.contains($0.id) }
                    // Retain only membership ids: a chunk answering
                    // after a removal re-added the removed song's
                    // privilege row.
                    merge(privileges: response.privileges,
                          retaining: Set((self.detail?.trackIds ?? []).map(\.id)))
                case .failure(let error):
                    if firstError == nil { firstError = error }
                }
            }
        }
        // Persist whatever landed, once -- including on the
        // error and superseded paths (the store's token check
        // keeps a superseded save from overwriting a newer
        // snapshot). Cancellation alone does not void the
        // partial progress; a generation/scope change does.
        if generation == loadGeneration, scope == accountScope() {
            await save(scope: scope, token: token, ignoringCancellation: true)
        }
        if superseded { return }
        if let firstError { throw firstError }
    }

    private func valid(_ generation: Int, scope: String?) -> Bool {
        generation == loadGeneration && !Task.isCancelled && scope == accountScope()
    }

    private func current(_ generation: Int, scope: String?, token: UUID?, background: Bool) async -> Bool {
        guard valid(generation, scope: scope) else { return false }
        // Each visible caller finishes its own list. The newest refresh alone
        // may save the shared snapshot; superseded background work can stop.
        if background, let snapshots, let scope, let token,
           !(await snapshots.isCurrent(id: playlistID, scope: scope, token: token)) { return false }
        return valid(generation, scope: scope)
    }

    private func save(scope: String?, token: UUID?, ignoringCancellation: Bool = false) async {
        guard let snapshots, let scope, let token, var detail, scope == accountScope(),
              ignoringCancellation || !Task.isCancelled else { return }
        detail.tracks = tracks
        try? await snapshots.save(.init(detail: detail, privileges: privileges), scope: scope, token: token)
    }

    private func merge(privileges list: [TrackPrivilege]?, retaining ids: Set<Int>? = nil) {
        // Publish a complete response once. Mutating the @Published dictionary
        // per song notifies every observer and can copy a retained dictionary
        // for each of the 500 entries in a page.
        var merged = ids.map { ids in privileges.filter { ids.contains($0.key) } } ?? privileges
        for privilege in list ?? [] {
            merged[privilege.id] = privilege
        }
        if merged != privileges { privileges = merged }
    }

    func remove(_ track: Track) async {
        removedTrackIDs.insert(track.id)
        tracks.removeAll { $0.id == track.id }
        detail?.tracks.removeAll { $0.id == track.id }
        detail?.trackIds.removeAll { $0.id == track.id }
        detail?.trackCount = detail?.trackIds.count ?? 0
        privileges[track.id] = nil
        if let scope = loadedScope, scope == accountScope() {
            try? await snapshots?.remove(trackID: track.id, playlistID: playlistID, scope: scope)
        }
    }

    private func applyingRecommendations(to snapshot: PlaylistSnapshot) -> PlaylistSnapshot {
        var snapshot = snapshot
        for (id, replacement) in recommendationReplacements {
            snapshot.replaceRecommendation(id, with: replacement)
        }
        return snapshot
    }

    @discardableResult
    func replaceRecommendation(_ rejected: Track, with replacement: Track) -> Task<Void, Never>? {
        guard tracks.replaceRecommendation(rejected, with: replacement) else { return nil }
        // A replacement occupies the same position in membership as in the
        // visible list, so subsequent pages and offline loads preserve it.
        for (id, previous) in recommendationReplacements where previous.id == rejected.id {
            recommendationReplacements[id] = replacement
        }
        recommendationReplacements[rejected.id] = replacement
        reducedRecommendationIDs.insert(rejected.id)
        if var detail {
            detail.tracks = tracks
            let snapshot = applyingRecommendations(to: .init(detail: detail, privileges: privileges))
            self.detail = snapshot.detail
            privileges = snapshot.privileges
        }
        guard let snapshots, let scope = loadedScope, scope == accountScope() else { return nil }
        return Task {
            guard scope == accountScope() else { return }
            try? await snapshots.replaceRecommendation(trackID: rejected.id, with: replacement,
                                                       playlistID: playlistID, scope: scope)
        }
    }
}
