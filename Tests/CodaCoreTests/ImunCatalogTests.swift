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

    @Test func playlistProvidersRoundTripWithPlaybackHandles() throws {
        // QQ/KuGou/Bodian songs saved into a personal playlist must
        // replay with the LX identity and handles the server resolve
        // asks on, and re-saving the replayed track must land on the
        // same provider/ID row.
        let cases: [(item: ImunCatalogItem, lx: String, lxID: String)] = [
            (.init(id: "0039MnYb0qxYhV", provider: "qq", kind: "song", title: "曲名",
                   subtitle: "歌手", coverURL: "", durationMS: 1000, trackCount: 0, playCount: 0,
                   metadata: ["album": "专辑", "artist": "歌手", "album_id": "albummid",
                              "qq_mid": "0039MnYb0qxYhV", "qq_media_mid": "media1"]),
             "tx", "0039MnYb0qxYhV"),
            (.init(id: String(repeating: "a", count: 32), provider: "kugou", kind: "song",
                   title: "曲名", subtitle: "歌手", coverURL: "", durationMS: 1000,
                   trackCount: 0, playCount: 0,
                   metadata: ["album": "专辑", "artist": "歌手", "album_id": "7",
                              "kugou_hash": String(repeating: "a", count: 32),
                              "kugou_album_audio_id": "42"]),
             "kg", String(repeating: "a", count: 32)),
            (.init(id: "228908", provider: "bodian", kind: "song", title: "曲名",
                   subtitle: "歌手", coverURL: "", durationMS: 1000, trackCount: 0, playCount: 0,
                   metadata: ["album": "专辑", "artist": "歌手", "bodian_music_id": "228908"]),
             "kw", "MUSIC_228908"),
        ]
        for (item, lx, lxID) in cases {
            let track = try #require(item.track())
            let source = try #require(track.platformSong)
            #expect(source.lxPlatform == lx)
            #expect(source.lxPlatformID == lxID)
            let decoded = try #require(ImunCatalogItem.from(source))
            #expect(decoded.key == item.key)
            for (key, value) in item.metadata where key.contains("_mid") || key.contains("hash")
                || key.contains("audio_id") || key.contains("music_id") {
                #expect(decoded.metadata[key] == value)
            }
        }
        let qq = try #require(cases[0].item.track()?.platformSong)
        #expect(qq.qqMid == "0039MnYb0qxYhV")
        #expect(qq.qqMediaMid == "media1")
        let kugou = try #require(cases[1].item.track()?.platformSong)
        #expect(kugou.kugouHash == String(repeating: "a", count: 32))
        #expect(kugou.kugouAlbumAudioId == "42")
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
