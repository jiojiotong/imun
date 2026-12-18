import Foundation

/// Where a gray track's replacement audio can come from: the imun
/// server's managed sources (`.custom`, its historical name), or one
/// of the app's own platforms other than the track's own.
enum AudioSourceID: String, CaseIterable, Hashable, Sendable {
    case custom
    case netease
    case qq
    case kugou
    case qishui

    /// Bodian has no unblock source of its own.
    init?(platform: MusicProvider) {
        switch platform {
        case .netease: self = .netease
        case .qq: self = .qq
        case .kugou: self = .kugou
        case .qishui: self = .qishui
        case .bodian: return nil
        }
    }

    var platform: MusicProvider? {
        switch self {
        case .custom: return nil
        case .netease: return .netease
        case .qq: return .qq
        case .kugou: return .kugou
        case .qishui: return .qishui
        }
    }

    var displayName: String {
        switch self {
        // The cache-record name for a server-resolved stream; kept
        // verbatim so entries written by older builds still map
        // back to this source. Not shown as a source list anywhere:
        // the client has no sources of its own.
        case .custom: return "自定义音源"
        default: return platform?.name ?? rawValue
        }
    }

    /// The server source: tried before the platforms.
    var isImported: Bool { platform == nil }
}

/// A playable stream and the tier it actually serves, when known.
struct UnblockStream: Sendable, Equatable {
    let url: URL
    let quality: AudioQuality?
    /// Bits per second, when the source reports it.
    var bitrate: Int? = nil
    /// The unified quality title, with the reported or estimated bitrate.
    var title: String? = nil
}

struct ResolvedAudioSource: Sendable {
    let id: AudioSourceID
    let url: URL
    let quality: AudioQuality?
    /// Bits per second, when the source reports it.
    let bitrate: Int?
    /// The unified quality title, with the reported or estimated bitrate.
    let title: String?

    var displayName: String { id.displayName }
}

/// The platform-neutral description of the song being looked for.
struct UnblockQuery: Sendable, Hashable {
    let origin: MusicProvider
    let title: String
    let artists: [String]
    let album: String
    let durationMS: Int
    /// The NetEase song ID when the track itself comes from NetEase.
    let neteaseID: Int?
    /// The track's own IDs on QQ Music or KuGou, for sources that take them directly.
    var platformSongID: Int? = nil
    var qqMid: String? = nil
    var qqMediaMid: String? = nil
    var kugouHash: String? = nil
    var kugouAlbumAudioID: String? = nil
    /// The LX platform and song ID the track carries from the server
    /// catalog (e.g. "kw" / "MUSIC_228908"). The resolve request
    /// sends these to the server, so its sources can be asked for
    /// the address directly with no identity search.
    var lxPlatform: String? = nil
    var lxPlatformID: String? = nil

    init(track: Track) {
        let platform = track.platformSong.map { MusicProvider(rawValue: $0.source.rawValue) ?? .netease } ?? .netease
        origin = platform
        title = track.name
        artists = track.artists.map(\.name).filter { !$0.isEmpty }
        album = track.album.name
        durationMS = track.durationMS
        neteaseID = platform == .netease && track.id > 0 ? track.id : nil
        if let song = track.platformSong {
            platformSongID = song.id
            qqMid = song.qqMid
            qqMediaMid = song.qqMediaMid
            kugouHash = song.kugouHash
            kugouAlbumAudioID = song.kugouAlbumAudioId
            lxPlatform = song.lxPlatform
            lxPlatformID = song.lxPlatformID
        }
    }

    init(origin: MusicProvider, title: String, artists: [String], album: String, durationMS: Int, neteaseID: Int? = nil,
         lxPlatform: String? = nil, lxPlatformID: String? = nil) {
        self.origin = origin
        self.title = title
        self.artists = artists
        self.album = album
        self.durationMS = durationMS
        self.neteaseID = neteaseID
        self.lxPlatform = lxPlatform
        self.lxPlatformID = lxPlatformID
    }

    var keyword: String {
        "\(title) \(artists.first ?? "")".trimmingCharacters(in: .whitespaces)
    }
}

/// One search hit on another platform, reduced to what matching needs.
struct UnblockCandidate<Payload> {
    let title: String
    let artist: String
    let album: String
    let durationMS: Int
    let payload: Payload
}

protocol UnblockSource: Sendable {
    var id: AudioSourceID { get }
    /// Whether the source can be tried at all right now (e.g. has an account).
    func isAvailable() async -> Bool
    /// Whether a signed-in account backs this source; signed-in sources go first.
    func isSignedIn() async -> Bool
    /// A full-length stream of the same recording, or nil when there is none.
    func resolve(_ query: UnblockQuery, quality: AudioQuality) async throws -> UnblockStream?
    /// The same lookup, told why it is being asked: every purpose
    /// resolves the tier it was asked for (playback passes the
    /// user's quality preference, `.qualitySwitch` its explicit
    /// tier); the purpose distinguishes failure recording and
    /// failure-memory behaviour. Sources that do not distinguish
    /// purposes use the default implementation, which ignores the
    /// purpose and resolves the tier it was asked for.
    func resolve(_ query: UnblockQuery, quality: AudioQuality, purpose: UnblockResolver.Purpose) async throws -> UnblockStream?
    /// Every tier this source serves for the recording, titled like the platform menus.
    func qualityOptions(_ query: UnblockQuery) async throws -> [AudioQualityOption]
}

enum AudioSourceProviderError: LocalizedError {
    case invalidResponse
    case invalidURL
    case missingBitrate
    case missingStreamURL

    var errorDescription: String? {
        switch self {
        case .invalidResponse: return "Invalid audio-source response"
        case .invalidURL: return "Invalid audio-source URL"
        case .missingBitrate: return "Audio-source response has no bitrate"
        case .missingStreamURL: return "Audio-source response has no stream URL"
        }
    }
}
