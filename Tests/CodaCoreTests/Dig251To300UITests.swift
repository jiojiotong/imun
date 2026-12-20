import Foundation
import Testing
@testable import CodaCore

/// Dig 251-300 (UI / interaction logic): regression coverage for the
/// extractable logic behind the view fixes.
@Suite("Dig251-300 UI logic")
@MainActor
struct Dig251To300UITests {

    // Pass 257: familiar-mode history normalization / ranking.
    @Test func listeningHistoryNormalizationTrimsMergesAndClamps() {
        let counts = ImunListeningHistory.normalizedCounts([
            " 周杰伦 ": NSNumber(value: 3),
            "周杰伦": NSNumber(value: 4),
            "林俊杰": NSNumber(value: -2),
            "": NSNumber(value: 9),
            "陈奕迅": NSNumber(value: Int.max),
            "坏数据": "not-a-number",
        ])
        #expect(counts["周杰伦"] == 7)
        #expect(counts["林俊杰"] == nil)
        #expect(counts["陈奕迅"] == 1_000_000)
        #expect(counts.count == 2)
    }

    @Test func listeningHistoryRankingIsDeterministicOnTies() {
        let ranked = ImunListeningHistory.rankedArtists(
            ["b": 2, "a": 2, "c": 5, "d": 0], limit: 3)
        #expect(ranked == ["c", "a", "b"])
        #expect(ImunListeningHistory.rankedArtists(["a": 1], limit: 0).isEmpty)
        #expect(ImunListeningHistory.rankedArtists(["a": 1], limit: -1).isEmpty)
    }

    // Pass 270/273: scalar caps must not split a grapheme cluster.
    @Test func cappedScalarsNeverSplitsGraphemeClusters() {
        // Family ZWJ sequence is one grapheme made of many scalars.
        let family = "👨‍👩‍👧‍👦"
        #expect(ImunServerAPI.cappedScalars("ab\(family)c", 3) == "ab")
        #expect(ImunServerAPI.cappedScalars("ab\(family)c", 2 + family.unicodeScalars.count) == "ab\(family)")
        // Combining mark stays with its base character.
        #expect(ImunServerAPI.cappedScalars("e\u{301}x", 1) == "")
        #expect(ImunServerAPI.cappedScalars("e\u{301}x", 2) == "e\u{301}")
        #expect(ImunServerAPI.cappedScalars("abc", 0).isEmpty)
        #expect(limitedPlaylistTitle(String(repeating: "歌", count: 600)).count == 512)
    }

    // Pass 262: one failing search shelf must not discard the rest.
    @Test func allSearchKeepsSuccessfulSectionsWhenOneShelfFails() async throws {
        let songs = try JSONDecoder().decode(
            NeteaseAPI.SearchResult.self,
            from: Data(#"{"songs":[{"id":7,"name":"song"}]}"#.utf8))
        let empty = NeteaseAPI.SearchResult(
            songs: nil, albums: nil, artists: nil, playlists: nil,
            songCount: nil, albumCount: nil, artistCount: nil, playlistCount: nil)
        let model = SearchViewModel(query: "song") { _, type, _, _ in
            switch type {
            case .songs: return songs
            case .artists: throw URLError(.notConnectedToInternet)
            default: return empty
            }
        }
        await model.load(tab: .all)
        #expect(model.songs.map(\.id) == [7])
        #expect(model.loadedTabs.contains(.all))
        #expect(model.errorMessage == nil)
    }

    @Test func allSearchReportsErrorOnlyWhenEveryShelfFails() async {
        let model = SearchViewModel(query: "song") { _, _, _, _ in
            throw URLError(.notConnectedToInternet)
        }
        await model.load(tab: .all)
        #expect(model.songs.isEmpty)
        #expect(!model.loadedTabs.contains(.all))
        #expect(model.errorMessage != nil)
    }
}
