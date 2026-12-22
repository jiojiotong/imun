#if os(iOS) || os(tvOS) || CODA_STREAMING_TESTS
import Foundation

/// Receives only bytes already fetched for playback. Disk work stays off both
/// the decoder and the audio render thread. Offsets refer to the original file,
/// including the MP4 atoms before the streaming parser rearranges them.
final class StreamingAudioCacheFile: @unchecked Sendable {
    struct Completed: Sendable {
        let byteCount: Int64
        let contentType: String?
    }

    private let queue = DispatchQueue(label: "coda.streaming-cache.write", qos: .utility)
    private let handle: FileHandle
    private let maximumBytes: Int64
    private let completion: @Sendable (Result<Completed, Error>) -> Void
    private var ranges = ByteRangePlanner()
    private var totalLength: Int64?
    private var validator: String?
    private var contentType: String?
    private var finished = false

    init(fileURL: URL, maximumBytes: Int64,
         completion: @escaping @Sendable (Result<Completed, Error>) -> Void) throws {
        handle = try FileHandle(forUpdating: fileURL)
        self.maximumBytes = maximumBytes
        self.completion = completion
    }

    func receive(_ chunk: HTTPAudioDataChunk) {
        queue.async { self.write(chunk) }
    }

    func cancel() {
        queue.async { self.finish(.failure(CancellationError())) }
    }

    private func write(_ chunk: HTTPAudioDataChunk) {
        guard !finished else { return }
        guard chunk.totalLength > 0, chunk.totalLength <= maximumBytes,
              chunk.offset >= 0, chunk.offset <= chunk.totalLength,
              !chunk.data.isEmpty, Int64(chunk.data.count) <= chunk.totalLength - chunk.offset,
              // MIME types are case-insensitive and may carry
              // parameters; "Text/HTML" / "application/json; charset="
              // slipped past the exact-match check into the cache.
              Self.isCacheableContentType(chunk.contentType) else {
            finish(.failure(URLError(.cannotDecodeContentData)))
            return
        }
        if let totalLength {
            // Same length and no validator is not the same
            // representation if the media type changed mid-stream;
            // splicing two encodings produced a corrupt cache file.
            guard totalLength == chunk.totalLength,
                  validator == nil || chunk.validator == nil || validator == chunk.validator,
                  contentType == nil || chunk.contentType == nil
                    || Self.normalizedContentType(contentType)
                        == Self.normalizedContentType(chunk.contentType) else {
                finish(.failure(URLError(.resourceUnavailable)))
                return
            }
            if validator == nil { validator = chunk.validator }
            if contentType == nil { contentType = chunk.contentType }
        } else {
            totalLength = chunk.totalLength
            validator = chunk.validator
            contentType = chunk.contentType
        }
        do {
            try handle.seek(toOffset: UInt64(chunk.offset))
            try handle.write(contentsOf: chunk.data)
            ranges.recordCached(chunk.offset..<(chunk.offset + Int64(chunk.data.count)))
            if ranges.isComplete(contentLength: chunk.totalLength) {
                try handle.synchronize()
                finish(.success(Completed(byteCount: chunk.totalLength, contentType: contentType)))
            }
        } catch {
            finish(.failure(error))
        }
    }

    /// "audio/mpeg; charset=x" and "Audio/MPEG" are one type;
    /// comparing the raw header failed the whole cache write
    /// when a CDN varied parameters between range responses.
    private static func normalizedContentType(_ contentType: String?) -> String {
        contentType?.split(separator: ";", maxSplits: 1).first?
            .trimmingCharacters(in: .whitespaces).lowercased() ?? ""
    }

    private static func isCacheableContentType(_ contentType: String?) -> Bool {
        guard contentType != nil else { return true }
        let type = normalizedContentType(contentType)
        return !type.hasPrefix("text/") && type != "application/json"
    }

    private func finish(_ result: Result<Completed, Error>) {
        guard !finished else { return }
        finished = true
        try? handle.close()
        completion(result)
    }
}
#endif
