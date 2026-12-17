import Foundation

extension ImunCatalogItem {
    // The provider's string ID survives an offline snapshot and a round trip through favorites.
    static func from(_ song: ProviderSong) -> ImunCatalogItem? {
        guard song.source == .netease || song.source == .qishui else { return nil }
        let code = song.source == .qishui ? "qs" : "wy"
        guard song.lxPlatform == nil || song.lxPlatform == code else { return nil }
        let remoteID = song.lxPlatformID ?? song.qishui?.trackID ?? String(song.id)
        guard !remoteID.isEmpty, !remoteID.hasPrefix("-") else { return nil }
        var values = ["album": song.album]
        values["album_id"] = song.catalogAlbumID ?? song.qishui?.albumID
        values["artist_id"] = song.catalogArtistID ?? song.qishui?.artists?.first?.id
        values["artist"] = song.qishui?.artists?.first?.name ?? song.artists.split(separator: "/").first.map { String($0).trimmingCharacters(in: .whitespaces) }
        return .init(id: remoteID, provider: song.source.rawValue, kind: "song", title: song.name,
                     subtitle: song.artists, coverURL: song.coverURL?.absoluteString ?? "",
                     durationMS: Int((song.duration * 1000).rounded()), trackCount: 0, playCount: 0, metadata: values)
    }

    func related(_ type: String) -> ImunCatalogItem? {
        guard type == "artist" || type == "album", let id = metadata[type + "_id"], !id.isEmpty,
              let title = metadata[type], !title.isEmpty else { return nil }
        let name = type == "album" ? subtitle : ""
        return .init(id: id, provider: provider, kind: type, title: title, subtitle: name,
                     coverURL: type == "album" ? coverURL : "", durationMS: nil,
                     trackCount: 0, playCount: 0, metadata: [:])
    }

    func track() -> Track? {
        guard kind == "song", let platform = MusicProvider(rawValue: provider),
              let origin = ProviderSongSource(rawValue: provider),
              origin == .netease || origin == .qishui, !id.isEmpty else { return nil }
        let mapped = PlatformMusicAPI.identifier(provider: platform, kind: "source-only", value: "\(provider)-\(id)")
        let songID = Int(id) ?? mapped
        let duration = min(max(0, durationMS ?? 0), 86_400_000)
        let album = metadata["album"] ?? ""
        let song = ProviderSong(id: songID, name: title, artists: subtitle, album: album,
            coverURL: coverURL.isEmpty ? nil : URL(string: coverURL), duration: Double(duration) / 1000,
            source: origin, qishui: nil, catalogArtistID: metadata["artist_id"], catalogAlbumID: metadata["album_id"],
            lxPlatform: origin == .qishui ? "qs" : "wy", lxPlatformID: id)
        return Track(id: mapped, song: song, artists: [ArtistRef(id: 0, name: subtitle)],
                     album: AlbumRef(id: 0, name: album, picUrl: coverURL.isEmpty ? nil : coverURL))
    }
}

@MainActor
struct ImunSongQueue {
    let songs: [ImunCatalogItem]
    let tracks: [Track]

    init(_ items: [ImunCatalogItem] = []) {
        var seen = Set<String>()
        var accepted: [ImunCatalogItem] = []
        var playable: [Track] = []
        for item in items where seen.insert(item.key).inserted {
            guard let track = item.track() else { continue }
            accepted.append(item)
            playable.append(track)
        }
        songs = accepted
        tracks = playable
    }

    func play(_ song: ImunCatalogItem? = nil) {
        guard !tracks.isEmpty else { return }
        let start = song.flatMap { chosen in songs.firstIndex { $0.key == chosen.key } }.map { tracks[$0] }
        PlayerService.shared.playSourcedTracks(tracks, startAt: start)
    }
}
