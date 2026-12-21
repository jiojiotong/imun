// Catalog item <-> playable track mapping for the imun server catalog.
import Foundation

extension ImunCatalogItem {
    /// Splits a joined credit string ("A / B", "A、B") into single
    /// artist names, in order, dropping empties and duplicates.
    static func splitArtists(_ joined: String) -> [String] {
        var seen = Set<String>()
        // Only the spaced joiner splits, so names like "AC/DC" survive.
        return joined
            .replacingOccurrences(of: "、", with: " / ")
            .components(separatedBy: " / ")
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty && seen.insert($0).inserted }
    }

    private static func cleaned(_ value: String?) -> String? {
        guard let value else { return nil }
        let trimmed = value.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty ? nil : trimmed
    }

    /// LX platform code for a stored provider, and back. Bodian rides
    /// the Kuwo (`kw`) identity: its music IDs are Kuwo rids.
    private static func lxCode(forProvider provider: String) -> String? {
        switch provider {
        case "netease": return "wy"
        case "qishui": return "qs"
        case "qq": return "tx"
        case "kugou": return "kg"
        case "bodian": return "kw"
        default: return nil
        }
    }

    private static func provider(forLXCode code: String) -> String? {
        switch code {
        case "wy": return "netease"
        case "qs": return "qishui"
        case "tx": return "qq"
        case "kg": return "kugou"
        case "kw": return "bodian"
        default: return nil
        }
    }

    private static func isKugouHash(_ value: String) -> Bool {
        value.count == 32 && value.allSatisfy { $0.isHexDigit }
    }

    /// Bodian music ID from a stored ID, which may carry the LX
    /// `MUSIC_` prefix; nil when what remains is not a numeric rid.
    private static func bodianMusicID(from storedID: String) -> String? {
        let bare = storedID.hasPrefix("MUSIC_") ? String(storedID.dropFirst(6)) : storedID
        return !bare.isEmpty && bare.allSatisfy({ $0.isNumber }) ? bare : nil
    }

    // The provider's string ID survives an offline snapshot and a round trip through favorites.
    // QQ/KuGou/Bodian songs save under their own provider (the server
    // accepts them in personal playlists); the handles playback needs
    // (QQ mid/media-mid, KuGou hash/album-audio ID, Bodian music ID)
    // ride in metadata so `track()` can rebuild the same identity.
    static func from(_ song: ProviderSong) -> ImunCatalogItem? {
        let provider: String
        let remoteID: String?
        if let lx = song.lxPlatform {
            // A source-only track's identity is its LX platform, even
            // when the carrier provider differs (a Kuwo hit rides the
            // bodian carrier). Unknown codes (e.g. Migu) have no
            // provider to store under.
            guard let mapped = Self.provider(forLXCode: lx),
                  let lxID = cleaned(song.lxPlatformID) else { return nil }
            provider = mapped
            // Normalize Kuwo's MUSIC_ prefix so re-saving a replayed
            // track lands on the same playlist row, not a duplicate.
            remoteID = mapped == "bodian" ? (bodianMusicID(from: lxID) ?? lxID) : lxID
        } else {
            provider = song.source.rawValue
            switch song.source {
            case .netease:
                // id 0 is the unknown placeholder, not a song:
                // saving it minted a favorite for remote id "0".
                remoteID = song.id > 0 ? String(song.id) : nil
            case .qishui:
                remoteID = cleaned(song.qishui?.trackID) ?? (song.id > 0 ? String(song.id) : nil)
            case .qq:
                remoteID = cleaned(song.qqMid) ?? (song.id > 0 ? String(song.id) : nil)
            case .kugou:
                remoteID = cleaned(song.kugouHash)?.lowercased()
                    ?? cleaned(song.kugouAlbumAudioId)
                    ?? (song.id > 0 ? String(song.id) : nil)
            case .bodian:
                remoteID = cleaned(song.bodian?.musicID) ?? (song.id > 0 ? String(song.id) : nil)
            }
        }
        // The server caps playlist song IDs at 256 characters.
        guard let remoteID, !remoteID.hasPrefix("-"), remoteID.count <= 256 else { return nil }
        var values = ["album": song.album]
        // Album/artist IDs only mean something on the carrier's own
        // platform; a cross-carrier LX identity must not inherit them.
        if provider == song.source.rawValue {
            switch song.source {
            case .netease:
                values["album_id"] = cleaned(song.catalogAlbumID)
                values["artist_id"] = cleaned(song.catalogArtistID)
            case .qishui:
                values["album_id"] = cleaned(song.catalogAlbumID) ?? cleaned(song.qishui?.albumID)
                values["artist_id"] = cleaned(song.catalogArtistID) ?? cleaned(song.qishui?.artists?.first?.id)
                values["artist"] = cleaned(song.qishui?.artists?.first?.name)
            case .qq:
                values["album_id"] = cleaned(song.qqAlbumMID) ?? cleaned(song.catalogAlbumID)
                values["artist_id"] = cleaned(song.qqArtistReferences?.first?.id) ?? cleaned(song.catalogArtistID)
                values["artist"] = cleaned(song.qqArtistReferences?.first?.name)
            case .kugou:
                values["album_id"] = cleaned(song.kugouAlbumId).flatMap { $0 == "0" ? nil : $0 }
                    ?? cleaned(song.catalogAlbumID)
                values["artist_id"] = cleaned(song.catalogArtistID)
            case .bodian:
                values["album_id"] = cleaned(song.bodian?.albumID) ?? cleaned(song.catalogAlbumID)
                values["artist_id"] = cleaned(song.bodian?.artists?.first?.id) ?? cleaned(song.catalogArtistID)
                values["artist"] = cleaned(song.bodian?.artists?.first?.name)
            }
        }
        if values["artist"] == nil {
            values["artist"] = splitArtists(song.artists).first
        }
        if provider == "qq" {
            values["qq_mid"] = cleaned(song.qqMid)
            values["qq_media_mid"] = cleaned(song.qqMediaMid)
        } else if provider == "kugou" {
            values["kugou_hash"] = cleaned(song.kugouHash)?.lowercased()
            values["kugou_album_audio_id"] = cleaned(song.kugouAlbumAudioId)
        } else if provider == "bodian" {
            values["bodian_music_id"] = cleaned(song.bodian?.musicID).flatMap { bodianMusicID(from: $0) }
                ?? bodianMusicID(from: remoteID)
        }
        // A NaN/infinite/huge duration traps Int(...) conversion;
        // clamp to the same day bound track() applies.
        let durationMS = song.duration.isFinite
            ? Int((min(max(song.duration, 0), 86_400) * 1000).rounded()) : 0
        return .init(id: remoteID, provider: provider, kind: "song", title: song.name,
                     subtitle: song.artists, coverURL: song.coverURL?.absoluteString ?? "",
                     durationMS: durationMS, trackCount: 0, playCount: 0, metadata: values)
    }

    func related(_ type: String) -> ImunCatalogItem? {
        // Album/artist favorites only open for NetEase/Qishui (the
        // server detail route); QQ/KuGou/Bodian rows get no such
        // entry instead of a favorite that can never be opened.
        guard provider == "netease" || provider == "qishui",
              type == "artist" || type == "album", let id = metadata[type + "_id"], !id.isEmpty,
              let title = metadata[type], !title.isEmpty else { return nil }
        let name = type == "album" ? subtitle : ""
        return .init(id: id, provider: provider, kind: type, title: title, subtitle: name,
                     coverURL: type == "album" ? coverURL : "", durationMS: nil,
                     trackCount: 0, playCount: 0, metadata: [:])
    }

    func track() -> Track? {
        guard kind == "song", let platform = MusicProvider(rawValue: provider),
              let origin = ProviderSongSource(rawValue: provider),
              Self.lxCode(forProvider: provider) != nil, !id.isEmpty else { return nil }
        let mapped = PlatformMusicAPI.identifier(provider: platform, kind: "source-only", value: "\(provider)-\(id)")
        let songID = Int(id) ?? mapped
        let duration = min(max(0, durationMS ?? 0), 86_400_000)
        let album = metadata["album"] ?? ""
        // The server joins credits into one subtitle string ("A / B");
        // playback needs them split, like the pre-server catalog's
        // per-artist refs: the identity search keywords and the LX
        // `singer` field both miss on the joined string. Metadata
        // carries the credits explicitly; subtitle is the fallback
        // (and may be the album name when a song has no credits).
        let credits = Self.splitArtists(metadata["artists"] ?? metadata["artist"] ?? subtitle)
        // Rebuild the platform handles `from(_:)` stored. A bare
        // stored ID doubles as the handle when it has the handle's
        // shape (QQ mid, KuGou hash, Bodian rid); a plain numeric QQ
        // or KuGou ID does not, and playback falls back to the
        // server's title/artist identity search for those.
        let qqMid = provider == "qq"
            ? (Self.cleaned(metadata["qq_mid"]) ?? (Int(id) == nil ? id : nil)) : nil
        let kugouHash = provider == "kugou"
            ? (Self.cleaned(metadata["kugou_hash"])?.lowercased()
               ?? (Self.isKugouHash(id) ? id.lowercased() : nil)) : nil
        let bodianMusicID = provider == "bodian"
            ? (Self.cleaned(metadata["bodian_music_id"]).flatMap { Self.bodianMusicID(from: $0) }
               ?? Self.bodianMusicID(from: id)) : nil
        // The LX identity the server resolve asks its sources on:
        // NetEase/Qishui IDs directly, QQ mid, KuGou hash, and Kuwo's
        // MUSIC_-prefixed rid for Bodian. No handle, no LX identity.
        let lx: (String, String)?
        switch provider {
        case "netease": lx = ("wy", id)
        case "qishui": lx = ("qs", id)
        case "qq": lx = qqMid.map { ("tx", $0) }
        case "kugou": lx = kugouHash.map { ("kg", $0) }
        case "bodian": lx = bodianMusicID.map { ("kw", "MUSIC_\($0)") }
        default: lx = nil
        }
        let song = ProviderSong(id: songID, name: title, artists: subtitle, album: album,
            coverURL: coverURL.isEmpty ? nil : URL(string: coverURL), duration: Double(duration) / 1000,
            source: origin,
            qqMid: qqMid,
            qqMediaMid: provider == "qq" ? Self.cleaned(metadata["qq_media_mid"]) : nil,
            qqAlbumMID: provider == "qq" ? Self.cleaned(metadata["album_id"]) : nil,
            kugouHash: kugouHash,
            kugouAlbumAudioId: provider == "kugou" ? Self.cleaned(metadata["kugou_album_audio_id"]) : nil,
            kugouAlbumId: provider == "kugou" ? Self.cleaned(metadata["album_id"]) : nil,
            qishui: nil, catalogArtistID: metadata["artist_id"], catalogAlbumID: metadata["album_id"],
            lxPlatform: lx?.0, lxPlatformID: lx?.1)
        return Track(id: mapped, song: song,
                     artists: credits.map { ArtistRef(id: 0, name: $0) },
                     album: AlbumRef(id: 0, name: album, picUrl: coverURL.isEmpty ? nil : coverURL))
    }
}

/// Mode-start redraw policy: when the first drawn batch is
/// entirely recent/current, a second draw usually fixes it --
/// but awaiting it unconditionally stacked a second full feed
/// wait (server budget 25s) in front of first sound even
/// though the first batch was playable. Race the redraw
/// against a short grace; past it, play the first batch
/// least-recent-first (the existing exhausted-pool fallback).
enum ModeRedrawPlan {
    static let graceSeconds: TimeInterval = 2.5
    static func shouldRace(hasPlayableFallback: Bool) -> Bool {
        hasPlayableFallback
    }
}

/// Endless-feed (listening mode / radio station) tail policy.
/// A radio detail is one feed batch, not a finite playlist:
/// playing it as a plain queue hit "已经是最后一首了" after a
/// handful of swipes with no refill request ever sent
/// (2026-12-22). Unfiltered radio playback therefore joins the
/// mode continuation: the tail refills before it runs out and
/// the swipe-up page stays alive while a draw is in flight. A
/// filtered subset stays finite — refilling it with unfiltered
/// radio songs would break the filter.
enum FeedContinuationPlan {
    /// Refill once this many songs (or fewer) remain after the
    /// current one, so a slow feed draw lands before the tail.
    static let refillRemainingThreshold = 3

    static func isEndlessRadio(kind: String, filterIsEmpty: Bool) -> Bool {
        kind == "radio" && filterIsEmpty
    }

    /// Served-ring identity for a station, namespaced so a
    /// station id can never collide with a mode id.
    static func radioRingID(itemKey: String) -> String {
        "radio:\(itemKey)"
    }

    /// Songs still ahead of the playhead. currentIndex walks
    /// the active (possibly shuffled) order; an insert
    /// interlude leaves it on the interrupted row, so the tail
    /// count plus the inserts still queued is the true
    /// remaining either way.
    static func remaining(activeCount: Int, currentIndex: Int,
                          playNextCount: Int) -> Int {
        activeCount - currentIndex - 1 + playNextCount
    }

    static func shouldRefill(remaining: Int) -> Bool {
        remaining <= refillRemainingThreshold
    }
}

@MainActor
struct ImunSongQueue {
    let songs: [ImunCatalogItem]
    let tracks: [Track]
    /// Row identity lookup: `isCurrent` scanned the whole
    /// queue per visible row per render (O(rows x queue) on a
    /// several-thousand-song playlist).
    let trackIDByKey: [String: Int]
    private let indexByKey: [String: Int]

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
        trackIDByKey = Dictionary(
            uniqueKeysWithValues: zip(accepted, playable).map { ($0.key, $1.id) })
        indexByKey = Dictionary(
            uniqueKeysWithValues: accepted.enumerated().map { ($1.key, $0) })
    }

    /// Returns whether playback actually took the queue, so sheet
    /// callers only dismiss on a real start. A named song that is
    /// not in the playable queue (its row could not map to a
    /// track) must not fall back to the head: tapping that row in
    /// a personal list played the first song instead, and an
    /// all-unplayable list dismissed its sheet in silence.
    @discardableResult
    func play(_ song: ImunCatalogItem? = nil) -> Bool {
        guard !tracks.isEmpty else {
            ToastCenter.shared.show("暂无可播放的歌曲")
            return false
        }
        let startIndex = song.flatMap { indexByKey[$0.key] }
        if song != nil, startIndex == nil {
            ToastCenter.shared.show("这首歌暂时无法播放")
            return false
        }
        let start = startIndex.map { tracks[$0] }
        PlayerService.shared.playSourcedTracks(tracks, startAt: start,
                                               startAtIndex: startIndex)
        return true
    }
}
