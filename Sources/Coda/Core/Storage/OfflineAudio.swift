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
        switch mimeType.lowercased().split(separator: ";").first
            .map({ $0.trimmingCharacters(in: .whitespaces) }) {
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
    let contentMD5: String

    var id: String {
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
        guard !identity.accountScope.isEmpty, validTrack, !identity.quality.isEmpty,
              identity.contentMD5.count == 32,
              identity.contentMD5.allSatisfy({ $0.isASCII && $0.isHexDigit }),
              byteCount > 0, byteCount <= 2_000_000_000,
              duration.isFinite, duration > 0 else { throw OfflineAudioError.invalidResource }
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
