#if os(iOS) || os(tvOS)
import Foundation

@MainActor
final class StreamingAudioCacheWriter {
    private nonisolated let file: StreamingAudioCacheFile

    private init(file: StreamingAudioCacheFile) { self.file = file }

    static func make(url: URL, track: Track, requestedQuality: String, servedQuality: String?,
                     source: AudioCacheSource, servedBitrate: Int? = nil,
                     scope: String?) async -> StreamingAudioCacheWriter? {
        let cache = AudioCache.shared
        let limit = await SettingsManager.shared.effectiveAudioCacheSizeMB()
        guard SettingsManager.shared.enableAudioCache, limit > 0 else { return nil }
        do {
            // The response MIME type supplies an extension for opaque CDN URLs.
            let ext = CachingAudioResourceLoader.fileExtension(for: url, contentType: nil) ?? "audio"
            let session = try await cache.beginWrite(trackID: track.id, requestedQuality: requestedQuality,
                servedQuality: servedQuality, source: source, servedBitrate: servedBitrate,
                fileExtension: ext, maximumSizeMB: limit,
                maximumEntryBytes: AudioCache.automaticPlaybackEntryMaximumBytes)
            do {
                let file = try StreamingAudioCacheFile(fileURL: session.partialFileURL,
                    maximumBytes: min(Int64(limit) * 1_000_000,
                                     AudioCache.automaticPlaybackEntryMaximumBytes)) { result in
                    Task { @MainActor in
                        do {
                            let completed = try result.get()
                            // An opaque address with a generic
                            // content type names nothing; sniff
                            // the bytes instead of discarding a
                            // complete song (same fallback as
                            // the queue prefetcher).
                            guard SettingsManager.shared.enableAudioCache,
                                  let ext = fileExtension(url: url, contentType: completed.contentType)
                                    ?? QueuePrefetcher.sniffedFileExtension(of: session.partialFileURL) else {
                                try? await cache.discard(session)
                                return
                            }
                            switch try await cache.commitAndRetain(session, byteCount: completed.byteCount,
                                contentType: completed.contentType, fileExtension: ext) {
                            case .retained(_, let lease):
                                try? await cache.release(lease)
                                await QueuePrefetcher.keepPlaybackData(track: track, scope: scope)
                            case .deferredDiscard, .rejectedForCurrentLimit:
                                try? await cache.discard(session)
                            }
                        } catch {
                            try? await cache.discard(session)
                        }
                    }
                }
                return StreamingAudioCacheWriter(file: file)
            } catch {
                try? await cache.discard(session)
                return nil
            }
        } catch {
            return nil
        }
    }

    private static func fileExtension(url: URL, contentType: String?) -> String? {
        // The bytes' own type wins over the URL label: a .mp3 URL
        // serving FLAC committed an .mp3 entry. audio/mpeg is the
        // exception -- NetEase labels full FLAC that way, so it
        // never overrides a known URL extension.
        let byType = CachingAudioResourceLoader.fileExtension(
            for: URL(fileURLWithPath: "/audio"), contentType: contentType)
        let urlExtension = url.pathExtension.lowercased()
        let urlKnown = CachingAudioResourceLoader
            .resourceContentType(for: urlExtension) != nil
        if let byType, byType != "mp3" || !urlKnown {
            return byType
        }
        return urlKnown ? urlExtension : byType
    }

    nonisolated func receive(_ chunk: HTTPAudioDataChunk) { file.receive(chunk) }
    func cancel() { file.cancel() }
    deinit { file.cancel() }
}
#endif
