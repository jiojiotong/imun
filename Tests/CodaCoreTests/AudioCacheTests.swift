import Foundation
import Testing
@testable import CodaCore

@Suite("Audio cache tests")
struct AudioCacheTests {
    @Test func cacheSizeSettingStaysWithinTheSupportedSteps() async {
        let normalizedValues = await MainActor.run {
            (
                SettingsManager.normalizedAudioCacheSizeMB(20),
                SettingsManager.normalizedAudioCacheSizeMB(550),
                SettingsManager.normalizedAudioCacheSizeMB(25_000)
            )
        }
        #expect(normalizedValues.0 == 100)
        #expect(normalizedValues.1 == 600)
        #expect(normalizedValues.2 == 10_000)
    }

    @Test func exactQualityHitRestoresMetadata() async throws {
        let (cache, directory) = makeCache()
        defer { try? FileManager.default.removeItem(at: directory) }

        try await write(
            trackID: 1,
            requestedQuality: "lossless",
            servedQuality: "exhigh",
            source: .netease,
            into: cache
        )

        let entry = try await cache.entry(
            for: 1,
            requestedQuality: "lossless"
        )

        #expect(entry?.metadata.servedQuality == "exhigh")
        #expect(entry?.metadata.source == .netease)
        // Written for this exact request: the best tier that
        // request produced, so it hits instead of re-resolving
        // the same song on every play.
        #expect(try await cache.entry(
            for: 1,
            requestedQuality: "lossless",
            requiresServedQuality: true
        ) != nil)
        #expect(try await cache.entry(
            for: 1,
            requestedQuality: "standard"
        ) == nil)

        // Served above the requested tier (server won flac for a
        // 320k request) is usable online, not rejected forever
        // while the prefetcher counts it cached.
        try await write(
            trackID: 11,
            requestedQuality: "exhigh",
            servedQuality: "lossless",
            source: .unblock("自定义音源"),
            into: cache
        )
        #expect(try await cache.entry(
            for: 11,
            requestedQuality: "exhigh",
            requiresServedQuality: true
        ) != nil)
        // Asking for the served tier now hits the same file...
        #expect(try await cache.entry(
            for: 11,
            requestedQuality: "lossless",
            requiresServedQuality: true
        ) != nil)
        // ...but a downgrade below the served tier does not: the
        // menu would show the lower tier while lossless played.
        #expect(try await cache.entry(
            for: 11,
            requestedQuality: "standard",
            requiresServedQuality: true
        ) == nil)

        // No served tier token at all: the exact-request entry
        // still hits (the prefetcher counted it cached by key).
        try await write(
            trackID: 12,
            requestedQuality: "exhigh",
            servedQuality: nil,
            source: .unblock("自定义音源"),
            into: cache
        )
        #expect(try await cache.entry(
            for: 12,
            requestedQuality: "exhigh",
            requiresServedQuality: true
        ) != nil)

        // Always-highest asks for jymaster; a hires file written
        // under a hires request is that same unified tier.
        try await write(
            trackID: 13,
            requestedQuality: "hires",
            servedQuality: "hires",
            source: .unblock("自定义音源"),
            into: cache
        )
        #expect(try await cache.entry(
            for: 13,
            requestedQuality: "jymaster",
            requiresServedQuality: true
        ) != nil)
    }

    @Test func commitRejectsTruncatedFile() async throws {
        let (cache, directory) = makeCache()
        defer { try? FileManager.default.removeItem(at: directory) }
        let session = try await cache.beginWrite(
            trackID: 21, requestedQuality: "exhigh", servedQuality: "exhigh",
            source: .unblock("自定义音源"), fileExtension: "mp3",
            maximumSizeMB: AudioCache.defaultMaximumSizeMB)
        try Data(repeating: 1, count: 100).write(to: session.partialFileURL)
        await #expect(throws: AudioCacheError.incompleteFile) {
            _ = try await cache.commitAndRetain(session, byteCount: 200, contentType: "audio/mpeg")
        }
        #expect(try await cache.entry(for: 21, requestedQuality: "exhigh") == nil)
    }

    @Test func reportedBitrateIsKeptAndOlderMetadataStillDecodes() throws {
        let metadata = AudioCacheMetadata(trackID: 9, requestedQuality: "lossless", servedQuality: "lossless",
                                          source: .unblock("备用音源"), contentType: nil, fileName: "9.flac",
                                          byteCount: 1, completedAt: Date(timeIntervalSince1970: 0),
                                          servedBitrate: 918_000)
        let roundTrip = try JSONDecoder().decode(AudioCacheMetadata.self, from: JSONEncoder().encode(metadata))
        #expect(roundTrip.servedBitrate == 918_000)

        var legacy = try JSONSerialization.jsonObject(with: JSONEncoder().encode(metadata)) as! [String: Any]
        legacy["servedBitrate"] = nil
        let older = try JSONDecoder().decode(AudioCacheMetadata.self,
                                             from: JSONSerialization.data(withJSONObject: legacy))
        #expect(older.servedBitrate == nil && older.trackID == 9)
    }

    @Test func unblockEntryKeepsItsSource() async throws {
        let (cache, directory) = makeCache()
        defer { try? FileManager.default.removeItem(at: directory) }

        try await write(
            trackID: 2,
            requestedQuality: "exhigh",
            servedQuality: nil,
            source: .unblock("QQ 音乐"),
            into: cache
        )

        let entry = try await cache.entry(for: 2, requestedQuality: "exhigh")
        #expect(entry?.metadata.source == .unblock("QQ 音乐"))
    }

    @Test func cacheUsageDeletesPartialFilesLeftByAnEarlierRun() async throws {
        let (cache, directory) = makeCache()
        defer { try? FileManager.default.removeItem(at: directory) }
        let partialDirectory = directory.appendingPathComponent("partial", isDirectory: true)
        try FileManager.default.createDirectory(at: partialDirectory, withIntermediateDirectories: true)
        let staleFile = partialDirectory.appendingPathComponent("interrupted.part")
        try Data([0x01]).write(to: staleFile)

        _ = try await cache.usage()

        #expect(!FileManager.default.fileExists(atPath: staleFile.path))
    }

    @Test func cacheUsageRecoversInvalidMetadataAndOrphanedFiles() async throws {
        let (cache, directory) = makeCache()
        defer { try? FileManager.default.removeItem(at: directory) }
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let invalidMetadata = directory.appendingPathComponent("7.json")
        let orphanedFile = directory.appendingPathComponent("7-interrupted.mp3")
        try Data("invalid".utf8).write(to: invalidMetadata)
        try Data([0x07]).write(to: orphanedFile)

        let usage = try await cache.usage()

        #expect(usage == .zero)
        #expect(!FileManager.default.fileExists(atPath: invalidMetadata.path))
        #expect(!FileManager.default.fileExists(atPath: orphanedFile.path))
    }

    @Test func releasingTheLastLeaseEnforcesTheLatestCacheLimit() async throws {
        let (cache, directory) = makeCache()
        defer { try? FileManager.default.removeItem(at: directory) }

        try await write(
            trackID: 3,
            requestedQuality: "exhigh",
            servedQuality: "exhigh",
            source: .netease,
            into: cache
        )
        try await write(
            trackID: 4,
            requestedQuality: "exhigh",
            servedQuality: "exhigh",
            source: .netease,
            into: cache
        )
        let playingEntry = try #require(await cache.entry(
            for: 3,
            requestedQuality: "exhigh"
        ))
        let lease = await cache.retain(playingEntry)

        try await cache.enforce(maximumSizeMB: 0)

        #expect(try await cache.fallbackEntry(for: 3) != nil)
        #expect(try await cache.fallbackEntry(for: 4) == nil)

        try await cache.release(lease)

        #expect(try await cache.fallbackEntry(for: 3) == nil)
    }

    @Test func completingAWriteUsesTheCurrentCacheLimit() async throws {
        let (cache, directory) = makeCache()
        defer { try? FileManager.default.removeItem(at: directory) }

        try await cache.enforce(maximumSizeMB: 500)
        let session = try await cache.beginWrite(
            trackID: 5,
            requestedQuality: "exhigh",
            servedQuality: "exhigh",
            source: .netease,
            fileExtension: "mp3",
            maximumSizeMB: 500
        )
        try Data(repeating: 0x05, count: 1_024).write(to: session.partialFileURL)

        try await cache.enforce(maximumSizeMB: 100)
        let result = try await cache.commitAndRetain(
            session,
            byteCount: 150_000_000,
            contentType: "audio/mpeg"
        )

        let wasRejected: Bool
        switch result {
        case .rejectedForCurrentLimit:
            wasRejected = true
        case .retained, .deferredDiscard:
            wasRejected = false
        }
        #expect(wasRejected)
        #expect(FileManager.default.fileExists(atPath: session.partialFileURL.path))
        #expect(try await cache.fallbackEntry(for: 5) == nil)

        try await cache.discard(session)

        #expect(!FileManager.default.fileExists(atPath: session.partialFileURL.path))
    }

    @Test func writeSessionAdoptsConfiguredLimitAboveTheDefault() async throws {
        let (cache, directory) = makeCache()
        defer { try? FileManager.default.removeItem(at: directory) }

        let session = try await cache.beginWrite(
            trackID: 8,
            requestedQuality: "hires",
            servedQuality: "hires",
            source: .netease,
            fileExtension: "flac",
            maximumSizeMB: 1_000
        )
        let byteCount: Int64 = 600_000_000
        let fileHandle = try FileHandle(forWritingTo: session.partialFileURL)
        try fileHandle.truncate(atOffset: UInt64(byteCount))
        try fileHandle.close()

        let result = try await cache.commitAndRetain(
            session,
            byteCount: byteCount,
            contentType: "audio/flac"
        )

        switch result {
        case .retained(_, let leaseID):
            try await cache.release(leaseID)
        case .deferredDiscard, .rejectedForCurrentLimit:
            Issue.record("The write should use its configured 1 GB limit.")
        }
    }

    @Test func clearingDuringAWriteDefersTemporaryFileRemoval() async throws {
        let (cache, directory) = makeCache()
        defer { try? FileManager.default.removeItem(at: directory) }

        let session = try await cache.beginWrite(
            trackID: 6,
            requestedQuality: "exhigh",
            servedQuality: "exhigh",
            source: .netease,
            fileExtension: "mp3",
            maximumSizeMB: 500
        )
        try Data(repeating: 0x06, count: 1_024).write(to: session.partialFileURL)

        try await cache.clear()
        let result = try await cache.commitAndRetain(
            session,
            byteCount: 1_024,
            contentType: "audio/mpeg"
        )

        let wasDeferred: Bool
        switch result {
        case .deferredDiscard:
            wasDeferred = true
        case .retained, .rejectedForCurrentLimit:
            wasDeferred = false
        }
        #expect(wasDeferred)
        #expect(FileManager.default.fileExists(atPath: session.partialFileURL.path))

        try await cache.discard(session)

        #expect(!FileManager.default.fileExists(atPath: session.partialFileURL.path))
    }

    @Test func resourceLoaderUsesAFileUTIAndRejectsFilesAboveTheCacheLimit() {
        #expect(CachingAudioResourceLoader.resourceContentType(for: "mp3") == "public.mp3")
        #expect(CachingAudioResourceLoader.resourceContentType(for: "jpg") == nil)
        #expect(CachingAudioResourceLoader.canCache(contentLength: 100_000_000, maximumSizeMB: 100))
        #expect(!CachingAudioResourceLoader.canCache(contentLength: 100_000_001, maximumSizeMB: 100))
    }

    @Test func rangePlannerSharesCachedAndInFlightBytes() {
        var planner = ByteRangePlanner()

        let firstRequest = planner.scheduleMissingRanges(in: 0..<100)
        #expect(firstRequest.map(\.range) == [0..<100])

        let overlappingRequest = planner.scheduleMissingRanges(in: 50..<150)
        #expect(overlappingRequest.map(\.range) == [100..<150])

        planner.recordCached(0..<100)
        #expect(planner.scheduleMissingRanges(in: 0..<150).isEmpty)

        planner.finish(firstRequest[0].id)
        planner.finish(overlappingRequest[0].id)
        planner.recordCached(100..<150)
        #expect(planner.isComplete(contentLength: 150))
    }

    @Test func clearingLeasedEntryRemovesItFromTheIndexImmediately() async throws {
        let (cache, directory) = makeCache()
        defer { try? FileManager.default.removeItem(at: directory) }
        try await write(trackID: 31, requestedQuality: "exhigh",
                        servedQuality: "exhigh", source: .netease, into: cache)
        let entry = try #require(await cache.entry(for: 31, requestedQuality: "exhigh"))
        let lease = await cache.retain(entry)
        try await cache.clear()
        // File survives for its reader, but the cleared song no
        // longer counts as cached or resolves for a new play.
        #expect(FileManager.default.fileExists(atPath: entry.fileURL.path))
        #expect(try await cache.fallbackEntry(for: 31) == nil)
        #expect(try await cache.cachedTrackIDs().isEmpty)
        try await cache.release(lease)
        #expect(!FileManager.default.fileExists(atPath: entry.fileURL.path))
    }

    private func makeCache() -> (AudioCache, URL) {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("AudioCacheTests-\(UUID().uuidString)", isDirectory: true)
        return (AudioCache(cacheDirectory: directory), directory)
    }

    private func write(
        trackID: Int,
        requestedQuality: String,
        servedQuality: String?,
        source: AudioCacheSource,
        into cache: AudioCache
    ) async throws {
        let session = try await cache.beginWrite(
            trackID: trackID,
            requestedQuality: requestedQuality,
            servedQuality: servedQuality,
            source: source,
            fileExtension: "mp3",
            maximumSizeMB: AudioCache.defaultMaximumSizeMB
        )
        let data = Data(repeating: UInt8(trackID), count: 1_024)
        try data.write(to: session.partialFileURL)
        let result = try await cache.commitAndRetain(
            session,
            byteCount: Int64(data.count),
            contentType: "audio/mpeg"
        )
        switch result {
        case .retained(_, let leaseID):
            try await cache.release(leaseID)
        case .deferredDiscard:
            throw AudioCacheWriteError.deferredDiscard
        case .rejectedForCurrentLimit:
            throw AudioCacheWriteError.rejectedForCurrentLimit
        }
    }
}

private enum AudioCacheWriteError: Error {
    case deferredDiscard
    case rejectedForCurrentLimit
}
