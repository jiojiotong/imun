import CryptoKit
import Foundation
import UniformTypeIdentifiers

enum OfflineAudioError: Error, Equatable {
    case invalidResource, unavailable, incomplete, invalidResponse, changedResource
    case checksumMismatch, invalidAudio, busy, retained, insufficientSpace
    case database(String)
}

enum OfflineAudioFormat: String, Codable, CaseIterable {
    case mp3, m4a, flac

    var contentType: String {
        UTType(filenameExtension: rawValue)?.identifier ?? "public.audio"
    }

    func accepts(mimeType: String?) -> Bool {
        // No Content-Type is not evidence against the file: byte
        // count, MD5 and a full decode still gate publishing.
        guard let mimeType else { return true }
        let essence = mimeType.lowercased().split(separator: ";").first
            .map { $0.trimmingCharacters(in: .whitespaces) } ?? ""
        // An empty/blank Content-Type is no evidence either.
        guard !essence.isEmpty else { return true }
        switch essence {
        case "application/octet-stream", "binary/octet-stream": return true
        // NetEase's CDN also labels full FLAC responses as audio/mpeg.
        // This is only a transport hint: size, MD5 and decoding still have
        // to match the API descriptor before the file can be published.
        case "audio/mpeg": return self == .mp3 || self == .flac
        case "audio/mp3", "audio/x-mp3", "audio/mpeg3", "audio/x-mpeg-3": return self == .mp3
        case "audio/mp4", "audio/x-m4a", "audio/m4a", "audio/mp4a-latm", "video/mp4": return self == .m4a
        case "audio/flac", "audio/x-flac", "application/flac", "application/x-flac": return self == .flac
        default: return false
        }
    }
}

/// Stable identity excludes signed/expiring CDN URLs. An MD5 from the source
/// identifies the expected representation; SHA256 is used for local filenames.
struct OfflineAudioIdentity: Codable, Hashable {
    let accountScope: String
    let trackID: Int
    let source: String
    let quality: String
    let format: OfflineAudioFormat
    /// Always lowercase. Providers disagree on MD5 casing, and
    /// the raw string fed the identity hash: the same file
    /// arriving with an uppercase MD5 became a second asset —
    /// a second record, a second file on disk, and a download
    /// that could not see its own completed copy.
    let contentMD5: String

    init(accountScope: String, trackID: Int, source: String, quality: String,
         format: OfflineAudioFormat, contentMD5: String) {
        self.accountScope = accountScope
        self.trackID = trackID
        self.source = source
        self.quality = quality
        self.format = format
        self.contentMD5 = contentMD5.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    }

    private enum CodingKeys: String, CodingKey {
        case accountScope, trackID, source, quality, format, contentMD5
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.init(accountScope: try container.decode(String.self, forKey: .accountScope),
                  trackID: try container.decode(Int.self, forKey: .trackID),
                  source: try container.decode(String.self, forKey: .source),
                  quality: try container.decode(String.self, forKey: .quality),
                  format: try container.decode(OfflineAudioFormat.self, forKey: .format),
                  contentMD5: try container.decode(String.self, forKey: .contentMD5))
    }

    func encode(to encoder: Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(accountScope, forKey: .accountScope)
        try container.encode(trackID, forKey: .trackID)
        try container.encode(source, forKey: .source)
        try container.encode(quality, forKey: .quality)
        try container.encode(format, forKey: .format)
        try container.encode(contentMD5, forKey: .contentMD5)
    }

    var id: String { id(contentMD5: contentMD5) }

    /// The id this identity had when its MD5 was stored
    /// uppercase, for migrating records/files written then.
    var legacyUppercaseID: String { id(contentMD5: contentMD5.uppercased()) }

    private func id(contentMD5: String) -> String {
        let fields = [accountScope, String(trackID), source, quality, format.rawValue, contentMD5]
        let data = Data(fields.map { "\($0.utf8.count):\($0)" }.joined().utf8)
        return SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }

    var scopeDirectory: String {
        SHA256.hash(data: Data(accountScope.utf8)).map { String(format: "%02x", $0) }.joined()
    }
}

struct OfflineAudioDescriptor: Codable, Equatable {
    let identity: OfflineAudioIdentity
    let byteCount: Int64
    let duration: TimeInterval

    func validate() throws {
        guard let provider = MusicProvider(rawValue: identity.source), provider.supportsDownloads else {
            throw OfflineAudioError.invalidResource
        }
        let validTrack = provider == .netease
            ? identity.trackID > 0
            : identity.trackID < 0 && identity.accountScope.hasPrefix("\(identity.source):")
        guard !identity.accountScope.isEmpty, identity.accountScope.count <= 512,
              validTrack, !identity.quality.isEmpty, identity.quality.count <= 64,
              identity.contentMD5.count == 32,
              identity.contentMD5.allSatisfy({ $0.isASCII && $0.isHexDigit }),
              byteCount > 0, byteCount <= 2_000_000_000,
              duration.isFinite, duration > 0, duration <= 24 * 3_600
        else { throw OfflineAudioError.invalidResource }
    }
}

struct OfflineAudioResource {
    let descriptor: OfflineAudioDescriptor
    let url: URL
}

struct OfflineAudioRecord: Codable {
    /// `partial` only appears in indexes written by earlier builds, which
    /// streamed audio into the store; it is retired on the next launch.
    enum State: String, Codable { case partial, verifying, complete, missing, deleting }
    let descriptor: OfflineAudioDescriptor
    var state: State = .verifying
    var retainedBy: Set<String> = []
    /// Orders the offline "recently played" list.
    var lastPlayed: Date?
    var verifiedModificationDate: Date?
    var id: String { descriptor.identity.id }
}

struct OfflinePlaybackLease {
    let token: UUID
    let descriptor: OfflineAudioDescriptor
    let url: URL
}
