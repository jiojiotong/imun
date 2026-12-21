import Foundation
import Testing
@testable import CodaCore

/// Click-to-play / playlist-fetch latency regressions: parallel
/// remaining-track chunks, mode redraw grace, O(1) row identity.
@Suite("Click play speed", .timeLimit(.minutes(1)))
@MainActor struct ClickPlaySpeedTests {
    private func response(ids: [Int], loaded: [Int]) throws -> NeteaseAPI.PlaylistDetailResponse {
        let json: [String: Any] = ["playlist": ["id": 1, "name": "Fixture", "trackCount": ids.count,
            "trackIds": ids.map { ["id": $0] }, "tracks": loaded.map { ["id": $0, "name": "Track \($0)", "dt": 3000] }]]
        return try JSONDecoder().decode(NeteaseAPI.PlaylistDetailResponse.self,
                                        from: JSONSerialization.data(withJSONObject: json))
    }

    @Test func remainingChunksFetchConcurrentlyAndLandInOrder() async throws {
        let ids = Array(1...2001)
        let first = try response(ids: ids, loaded: [1])
        var active = 0
        var maxActive = 0
        var chunkStarts: [Int] = []
        let model = PlaylistContent(playlistID: 1, snapshots: nil, accountScope: { "a" },
            detailLoader: { _ in first }, tracksLoader: { chunk in
                active += 1
                maxActive = max(maxActive, active)
                chunkStarts.append(chunk[0])
                // Later chunks answer first: assembly must still
                // follow trackIds order.
                try await Task.sleep(for: .milliseconds(chunk[0] == 2 ? 60 : 10))
                active -= 1
                return .init(songs: try response(ids: chunk, loaded: chunk).playlist.tracks,
                             privileges: [])
            })
        await model.load()
        #expect(model.tracks.map(\.id) == ids)
        #expect(model.errorMessage == nil)
        // Four chunks (500/500/500/500) overlapped instead of
        // paying four serial round trips.
        #expect(maxActive > 1)
        #expect(Set(chunkStarts) == [2, 502, 1002, 1502])
    }

    @Test func aFailedChunkPersistsTheChunksThatLanded() async throws {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent("coda-click-speed-\(UUID())")
        defer { try? FileManager.default.removeItem(at: root) }
        let store = PlaylistSnapshotStore(directory: root)
        let ids = Array(1...1501)
        let first = try response(ids: ids, loaded: [1])
        let model = PlaylistContent(playlistID: 1, snapshots: store, accountScope: { "a" },
            detailLoader: { _ in first }, tracksLoader: { chunk in
                if chunk[0] == 502 { throw URLError(.networkConnectionLost) }
                return .init(songs: try response(ids: chunk, loaded: chunk).playlist.tracks,
                             privileges: [])
            })
        await model.load()
        #expect(model.errorMessage != nil)
        // Chunks before and after the failure both landed and
        // persisted; only the missing 500 refetch next time.
        #expect(model.tracks.count == 1001)
        let saved = await store.load(id: 1, scope: "a")
        #expect(saved?.detail.tracks.count == 1001)
        #expect(saved?.detail.trackIds.count == 1501)
    }

    @Test func modeRedrawRacesOnlyWithAPlayableFallback() {
        #expect(ModeRedrawPlan.shouldRace(hasPlayableFallback: true))
        #expect(!ModeRedrawPlan.shouldRace(hasPlayableFallback: false))
        #expect(ModeRedrawPlan.graceSeconds > 0 && ModeRedrawPlan.graceSeconds <= 5)
    }

    @Test func songQueueRowIdentityIsIndexed() {
        let items = (1...3).map {
            ImunCatalogItem(id: "\($0)", provider: "netease", kind: "song",
                            title: "Song \($0)", subtitle: "Artist", coverURL: "",
                            durationMS: 180_000, trackCount: 0, playCount: 0,
                            metadata: [:])
        }
        let queue = ImunSongQueue(items)
        #expect(queue.songs.count == 3)
        for (item, track) in zip(queue.songs, queue.tracks) {
            #expect(queue.trackIDByKey[item.key] == track.id)
        }
        #expect(queue.trackIDByKey["netease/song/999"] == nil)
    }
}
