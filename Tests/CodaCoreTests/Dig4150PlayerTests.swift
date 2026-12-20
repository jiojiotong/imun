import Foundation
import Testing
@testable import CodaCore

/// Dig 41-50 (client player edges).
@Suite("Dig41-50 player edges")
struct Dig4150PlayerTests {

    // Pass 41: caching resource loader header math
    @Test func contentRangeRejectsOverflowAndPastTotal() {
        #expect(CachingAudioResourceLoader.parseContentRange(
            "bytes 0-\(Int64.max)/\(Int64.max)") == nil)
        #expect(CachingAudioResourceLoader.parseContentRange(
            "bytes 0-100/100") == nil)
        let ok = CachingAudioResourceLoader.parseContentRange("bytes 0-99/100")
        #expect(ok?.lowerBound == 0 && ok?.upperBound == 100 && ok?.totalLength == 100)
        #expect(CachingAudioResourceLoader.canCache(
            contentLength: 100, maximumSizeMB: 10_000_000_000_000))
        #expect(!CachingAudioResourceLoader.canCache(
            contentLength: 100_000_001, maximumSizeMB: 100))
        #expect(CachingAudioResourceLoader.fileExtension(
            for: URL(string: "https://cdn.example/audio")!,
            contentType: " audio/mpeg ; charset=binary") == "mp3")
    }

    // Pass 42: FLAC seek table overflow
    @Test func flacSeekSaturatesInsteadOfTrapping() {
        let table = FLACSeekTable(audioStart: 100, sampleRate: 44_100, points: [
            .init(sample: 0, offset: 0),
            .init(sample: 441_000, offset: 1_000),
        ])
        #expect(table.point(atOrBefore: 1e20)?.sample == 441_000)
        #expect(table.byteOffset(of: .init(sample: 1, offset: UInt64.max)) == Int64.max)
        #expect(table.time(of: table.points[1]) == 10)
    }

    // Pass 43: byte range planner
    @Test func rangePlannerCompletesOnOvershootAndClampsNegative() {
        var planner = ByteRangePlanner()
        planner.recordCached(-50..<150)
        #expect(planner.isComplete(contentLength: 100))
        #expect(planner.scheduleMissingRanges(in: -10..<50).isEmpty)
        #expect(!planner.isComplete(contentLength: 0))
    }

    // Pass 45: engine audio cache
    @Test func engineCacheZeroByteIsMissAndMissingPartKeepsFinal() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("coda-dig4150-\(UUID())")
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let cache = EngineAudioCache(directory: directory, limitBytes: 1_000_000)
        let key = EngineAudioCache.Key(trackID: 7, level: "exhigh",
                                       source: "netease", fileExtension: "mp3")
        let final = directory.appendingPathComponent("7-exhigh-netease.mp3")
        try Data().write(to: final)
        #expect(await cache.cachedFileURL(for: key) == nil)
        try Data([1, 2, 3]).write(to: final)
        #expect(await cache.cachedFileURL(for: key) != nil)
        // No .part on disk: commit must throw and keep the final file.
        await #expect(throws: (any Error).self) {
            try await cache.commitPartFile(for: key)
        }
        #expect(FileManager.default.fileExists(atPath: final.path))
    }

    @Test func engineCacheEvictionSparesDirectories() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("coda-dig4150-\(UUID())")
        let sub = directory.appendingPathComponent("keep")
        try FileManager.default.createDirectory(at: sub, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        try Data(repeating: 1, count: 500).write(to: sub.appendingPathComponent("x.bin"))
        try Data(repeating: 2, count: 500).write(
            to: directory.appendingPathComponent("9-exhigh-netease.mp3"))
        let cache = EngineAudioCache(directory: directory, limitBytes: 100)
        await cache.evictIfNeeded(sparing: nil)
        #expect(FileManager.default.fileExists(atPath: sub.appendingPathComponent("x.bin").path))
    }

    // Pass 47: lyric clock / timeline
    @Test func lyricClockAndTimelineRejectNonFinite() {
        var clock = LyricPlaybackClock()
        let date = Date(timeIntervalSince1970: 1_000)
        clock.reanchor(to: 10, rate: 1e308, at: date)
        let projected = clock.position(at: date.addingTimeInterval(10), duration: 0)
        #expect(projected.isFinite && projected <= 50)
        let lines = [TimedLyricLine(id: "a", time: 0, duration: .infinity, text: "x")]
        let position = LyricPlaybackTimeline.position(at: 5, in: lines)
        #expect(position.nextTransitionTime == nil)
        #expect(LyricPlaybackTimeline.position(at: .nan, in: lines)
            .highlightedLyricID == nil)
    }

    // Pass 48: spectrum onset detector
    @Test func onsetDetectorSurvivesNaN() {
        var detector = SpectrumOnsetDetector()
        _ = detector.advance(flux: .nan, audible: true, delta: .nan)
        _ = detector.advance(flux: 0, audible: true, delta: 0.012)
        #expect(detector.advance(flux: 1, audible: true, delta: 0.012) > 0)
        let mailbox = SpectrumOnsetMailbox()
        #expect(!mailbox.publish(bass: .nan, melody: 1, now: .nan))
        #expect(mailbox.publish(bass: .nan, melody: 0.5, now: 10))
        #expect(mailbox.take(now: 10.01).melody == 0.5)
    }

    // Pass 49: loudness compensation
    @Test func loudnessGainAndPadRejectNonFinite() {
        #expect(LoudnessCompensation.gain(fromDB: .nan) == 1)
        #expect(LoudnessCompensation.gain(fromDB: 10_000).isFinite)
        #expect(LoudnessCompensation.linearGain(-10_000) > 0)
        #expect(LoudnessCompensation.timePitchPadDB(
            forPeakDBFS: 0, afterTrimDB: .nan) == 0)
        #expect(LoudnessCompensation.boostHeadroomDB(
            for: nil, afterTrimDB: -.infinity) == 0)
    }
}
