import Foundation
import Testing
@testable import CodaCore

@Suite("imun public catalog")
@MainActor
struct ImunCatalogTests {
    @Test func retainsSourceAfterRestartAndSeparatesEqualRemoteIDs() throws {
        let remote = "18446744073709551613"
        let items = ["netease", "qishui"].map {
            ImunCatalogItem(id: remote, provider: $0, kind: "song", title: "曲名", subtitle: "歌手",
                            coverURL: "", durationMS: 218133, trackCount: 0, playCount: 0,
                            metadata: ["album": "专辑", "artist": "歌手", "artist_id": "83"])
        }
        let queue = ImunSongQueue(items + items)
        try #require(queue.tracks.count == 2)
        #expect(queue.tracks[0].id != queue.tracks[1].id)
        let saved = try JSONEncoder().encode(queue.tracks)
        let restored = try JSONDecoder().decode([Track].self, from: saved)
        for (item, track) in zip(items, restored) {
            let source = try #require(track.platformSong)
            #expect(source.lxPlatformID == remote)
            #expect(source.lxPlatform == (item.provider == "qishui" ? "qs" : "wy"))
            let decoded = try #require(ImunCatalogItem.from(source))
            #expect(decoded.key == item.key)
            #expect(decoded.durationMS == item.durationMS)
            #expect(decoded.title == item.title)
            #expect(item.related("artist")?.id == "83")
        }
    }

    @Test func serverCreditsSplitIntoSingleArtists() throws {
        // The server joins credits into one subtitle; playback needs
        // them split for identity-search keywords and the LX singer.
        #expect(ImunCatalogItem.splitArtists("周杰伦 / 温岚") == ["周杰伦", "温岚"])
        #expect(ImunCatalogItem.splitArtists("AC/DC") == ["AC/DC"])
        #expect(ImunCatalogItem.splitArtists("") == [])
        let item = ImunCatalogItem(id: "123", provider: "netease", kind: "song", title: "屋顶",
                                   subtitle: "周杰伦 / 温岚", coverURL: "", durationMS: 1000,
                                   trackCount: 0, playCount: 0,
                                   metadata: ["album": "专辑", "artists": "周杰伦 / 温岚", "artist": "周杰伦"])
        let track = try #require(item.track())
        #expect(track.artists.map(\.name) == ["周杰伦", "温岚"])
        #expect(track.platformSong?.lxPlatform == "wy")
        #expect(track.platformSong?.lxPlatformID == "123")
    }

    @Test func favoriteUsesProviderIDInsteadOfDatabaseID() throws {
        let json = #"{"id":42,"kind":"radio","provider":"qishui","remote_id":"7408841206895099931","title":"电台","subtitle":"","cover_url":"","payload":{"track_count":"6"}}"#
        let row = try JSONDecoder().decode(ImunFavorite.self, from: Data(json.utf8))
        #expect(row.item.id == "7408841206895099931")
        #expect(row.item.key == "qishui/radio/7408841206895099931")
        #expect(row.item.trackCount == 6)
        #expect(row.item.track() == nil)
    }
}
