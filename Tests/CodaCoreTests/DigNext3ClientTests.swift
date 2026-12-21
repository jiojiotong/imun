import Foundation
import Testing
@testable import CodaCore

@Suite("dig-next3 client playback/UI")
@MainActor
struct DigNext3ClientTests {
    private func track(_ id: Int) throws -> Track {
        try JSONDecoder().decode(Track.self, from: JSONSerialization.data(
            withJSONObject: ["id": id, "name": "Track \(id)", "dt": 180_000]))
    }

    @Test func clickingSecondDuplicateStartsAtThatOccurrence() throws {
        let tracks = try [track(1), track(2), track(1), track(3)]
        // Identical duplicates are equal values: value lookup alone
        // always resolves to the first copy.
        #expect(PlaybackQueuePlan.startIndex(
            tracks: tracks, startAt: tracks[2], startAtIndex: nil) == 0)
        #expect(PlaybackQueuePlan.startIndex(
            tracks: tracks, startAt: tracks[2], startAtIndex: 2) == 2)
    }

    @Test func staleStartIndexFallsBackToValueLookup() throws {
        let tracks = try [track(1), track(2), track(1), track(3)]
        // Index now names a different song (list changed under tap).
        #expect(PlaybackQueuePlan.startIndex(
            tracks: tracks, startAt: tracks[2], startAtIndex: 1) == 0)
        #expect(PlaybackQueuePlan.startIndex(
            tracks: tracks, startAt: tracks[3], startAtIndex: 99) == 3)
        #expect(PlaybackQueuePlan.startIndex(
            tracks: tracks, startAt: nil, startAtIndex: nil) == 0)
        #expect(PlaybackQueuePlan.startIndex(
            tracks: tracks, startAt: nil, startAtIndex: 2) == 2)
    }

    @Test func invisibleOnlyPlatformQueryNeverSearches() async throws {
        var calls = 0
        let model = SearchViewModel(query: "\u{200B}\u{FEFF} ") { _, _, _, _ in
            calls += 1
            return try JSONDecoder().decode(NeteaseAPI.SearchResult.self,
                from: Data(#"{"songs":[{"id":1,"name":"song"}]}"#.utf8))
        }
        await model.load(tab: .songs)
        #expect(calls == 0)
        #expect(model.songs.isEmpty)
        #expect(!model.loadedTabs.contains(.songs))
    }

    @Test func invisibleScalarsAreStrippedFromPlatformQuery() async throws {
        var seen: [String] = []
        let model = SearchViewModel(query: " \u{200B}hello\u{202E} ") { query, _, _, _ in
            seen.append(query)
            return try JSONDecoder().decode(NeteaseAPI.SearchResult.self,
                from: Data(#"{"songs":[{"id":1,"name":"song"}]}"#.utf8))
        }
        await model.load(tab: .songs)
        #expect(seen == ["hello"])
        #expect(model.songs.map(\.id) == [1])
    }
}
