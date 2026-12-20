import Foundation
import Testing
@testable import CodaCore

/// Dig passes 51-100 (cache/download/NAS), client half: regression
/// tests for the fixes in this round.
@Suite("Dig 51-100 cache/download")
struct Dig500CacheTests {
    @Test func audioCacheRejectsTraversalAndEmptyMetadata() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("Dig500Cache-\(UUID().uuidString)", isDirectory: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let cache = AudioCache(cacheDirectory: directory)
        // Force directory creation, then plant hostile metadata.
        _ = try await cache.cachedTrackIDs()
        for (trackID, fileName, byteCount) in [(41, "..", Int64(10)),
                                               (42, "partial", Int64(10)),
                                               (43, "43.json", Int64(10)),
                                               (44, "44.mp3", Int64(0))] {
            let metadata = AudioCacheMetadata(
                trackID: trackID, requestedQuality: "exhigh",
                servedQuality: "exhigh", source: .netease,
                contentType: "audio/mpeg", fileName: fileName,
                byteCount: byteCount, completedAt: Date())
            try JSONEncoder().encode(metadata).write(
                to: directory.appendingPathComponent("\(trackID).json"))
            if byteCount == 0 {
                try Data().write(to: directory.appendingPathComponent(fileName))
            }
            #expect(try await cache.entry(for: trackID, requestedQuality: "exhigh") == nil)
        }
        // The parent of the cache directory was not deleted.
        #expect(FileManager.default.fileExists(atPath: directory.path))
        #expect(FileManager.default.fileExists(
            atPath: directory.appendingPathComponent("partial").path))
    }

    @Test func offlineReimportRepairsCompleteRecordWithMissingFile() async throws {
        let fixture = try OfflineAudioFixture(.flac)
        let store = fixture.store()
        defer { try? FileManager.default.removeItem(at: store.directory) }
        try await store.importFixture(fixture.data, descriptor: fixture.descriptor)
        let lease = try #require(try await store.acquire(
            accountScope: "test-account", trackID: 1, preferredQuality: "exhigh"))
        try await store.release(lease)
        // File vanishes behind the app's back; the record stays complete.
        try FileManager.default.removeItem(at: lease.url)
        try await store.importFixture(fixture.data, descriptor: fixture.descriptor)
        let repaired = try #require(try await store.acquire(
            accountScope: "test-account", trackID: 1, preferredQuality: "exhigh"))
        #expect(try Data(contentsOf: repaired.url) == fixture.data)
        try await store.release(repaired)
    }

    @Test func storageClearKeepsRecentEmptyStagingFolder() throws {
        let base = FileManager.default.temporaryDirectory
            .appendingPathComponent("Dig500Storage-\(UUID().uuidString)", isDirectory: true)
        defer { try? FileManager.default.removeItem(at: base) }
        let staging = base.appendingPathComponent("staging", isDirectory: true)
        let stale = base.appendingPathComponent("stale", isDirectory: true)
        for directory in [staging, stale] {
            try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        }
        try FileManager.default.setAttributes(
            [.modificationDate: Date().addingTimeInterval(-3_600)],
            ofItemAtPath: stale.path)
        let failed = StorageSpaceModel.remove(
            [base], keepingModifiedAfter: Date().addingTimeInterval(-600))
        #expect(!failed)
        #expect(FileManager.default.fileExists(atPath: staging.path))
        #expect(!FileManager.default.fileExists(atPath: stale.path))
    }

    #if os(macOS)
    @Test func engineCacheIgnoresZeroByteEntries() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("Dig500Engine-\(UUID().uuidString)", isDirectory: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        try Data().write(to: directory.appendingPathComponent("7-exhigh-netease.mp3"))
        try Data(repeating: 1, count: 100).write(
            to: directory.appendingPathComponent("8-exhigh-netease.mp3"))
        let cache = EngineAudioCache(directory: directory, limitBytes: 1_000_000)
        #expect(await cache.cachedFileURL(trackID: 7) == nil)
        #expect(await cache.cachedFileURL(trackID: 8) != nil)
        #expect(await cache.cachedTrackIDs() == [8])
    }
    #endif
}
