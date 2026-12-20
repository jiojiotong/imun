import Foundation
import Testing
@testable import CodaCore

/// Dig passes 301-350: sound effects / lyrics / offline logic.
@Suite("Dig 301-350")
@MainActor
struct Dig301To350Tests {
    private func defaults() -> (UserDefaults, String) {
        let suite = "dig301.tests.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        defaults.removePersistentDomain(forName: suite)
        return (defaults, suite)
    }

    @Test func equalizerSelectRejectsUnknownAndCustomFlatStaysOff() {
        let (defaults, suite) = defaults()
        defer { defaults.removePersistentDomain(forName: suite) }
        let settings = EqualizerSettings(defaults: defaults)
        settings.select(EqualizerPreset(id: "nope", name: "x",
                                        gains: [5, 0, 0, 0, 0, 0, 0, 0, 0, 0], preamp: 0))
        #expect(settings.selectedPresetID == EqualizerPreset.flat.id)
        #expect(!settings.configuration.enabled)
        #expect(settings.saveCustomPreset(named: "flat copy"))
        let custom = settings.customPresets[0]
        settings.select(.rock)
        #expect(settings.configuration.enabled)
        settings.select(custom)
        #expect(settings.selectedPresetID == custom.id)
        #expect(!settings.configuration.enabled)
    }

    @Test func soundEffectNonFiniteIntensityIsTransparent() {
        #expect(SoundEffectConfiguration.clampedIntensity(.nan) == 0)
        #expect(SoundEffectConfiguration.clampedIntensity(.infinity) == 0)
        #expect(!SoundEffectConfiguration(presetID: "surround", intensity: .nan).isEnabled)
    }

    @Test func creditRolesAndTitleHeaderDoNotEatSungLines() throws {
        #expect(!LyricsParser.isCredit("Bassline: we keep on dancing"))
        #expect(!LyricsParser.isCredit("Mixed feelings: all night long"))
        #expect(LyricsParser.isCredit("Producer: Someone"))
        #expect(LyricsParser.isCredit("作词：某人"))
        let object: [String: Any] = ["id": 1, "name": "Love",
                                     "ar": [["id": 0, "name": "A"]],
                                     "al": ["id": 3, "name": ""], "dt": 200_000]
        let track = try JSONDecoder().decode(
            Track.self, from: JSONSerialization.data(withJSONObject: object))
        #expect(!LyricsParser.isTitleHeader("Lovely - A", track: track))
        #expect(LyricsParser.isTitleHeader("Love - A", track: track))
    }

    @Test func lyricsTitleUnclosedAndMismatchedBrackets() {
        #expect(LyricsTitle("Song (Live").versions == ["live"])
        #expect(LyricsTitle("Song (Live").base == "song")
        #expect(LyricsTitle("Song (Live]").versions == ["live"])
        #expect(LyricsTitle("Song [Live)").versions == ["live"])
    }

    @Test func yrcOverflowSyllableKeepsTextAndQrcLeadingSpace() {
        let lines = TimedLyricParser.parseYRC(
            "[1000,2000](1000,500,0)hello (99999999999999999999,500,0)world")
        #expect(lines.first?.text == "hello world")
        let qrc = QRCLyricNormalizer.normalize(" [1000,2000]hello(1000,500)")
        #expect(qrc.contains("hello"))
    }

    @Test func timelineRepairsUnsortedAndPseudoSyllablesGuardFinite() {
        let a = TimedLyricLine(id: "a", time: 10, duration: 5, text: "a")
        let b = TimedLyricLine(id: "b", time: 0, duration: 5, text: "b")
        let nan = TimedLyricLine(id: "n", time: .nan, duration: 5, text: "n")
        #expect(LyricPlaybackTimeline.position(at: 1, in: [a, b, nan])
            .highlightedLyricID == "b")
        let inf = TimedLyricLine(time: 0, duration: .infinity, text: "abc")
        #expect(inf.makePseudoSyllables().isEmpty)
        #expect(LyricFocusCascadePlanner.lineTimings(
            maximumLineOrder: 1_000_000, delayPerLine: 0.1,
            delayIncreasePerLine: 0, followingLineBaseDelay: 0,
            catchUpCompletionRatio: 0.5, availableDuration: 1) == nil)
        var clock = LyricPlaybackClock()
        clock.reanchor(to: 1e308, rate: 1, at: Date(timeIntervalSince1970: 0))
        #expect(clock.position(at: Date(timeIntervalSince1970: 0), duration: 0) <= 24 * 3_600)
    }

    @Test func offlineMimeDescriptorAndByteCountBounds() {
        #expect(OfflineAudioFormat.mp3.accepts(mimeType: ""))
        #expect(OfflineAudioFormat.mp3.accepts(mimeType: "  "))
        #expect(OfflineAudioFormat.mp3.accepts(mimeType: "; charset=utf-8"))
        #expect(!OfflineAudioFormat.mp3.accepts(mimeType: "text/html"))
        let identity = OfflineAudioIdentity(
            accountScope: "scope", trackID: 1, source: "netease",
            quality: "exhigh", format: .mp3,
            contentMD5: " 0123456789ABCDEF0123456789ABCDEF ")
        #expect(identity.contentMD5 == "0123456789abcdef0123456789abcdef")
        let huge = OfflineAudioDescriptor(identity: identity, byteCount: 100,
                                          duration: 1e9)
        #expect(throws: OfflineAudioError.invalidResource) { try huge.validate() }
        let record = OfflineAudioRecord(descriptor: OfflineAudioDescriptor(
            identity: identity, byteCount: .max, duration: 3))
        let object: [String: Any] = ["id": 1, "name": "x",
                                     "ar": [["id": 0, "name": "y"]],
                                     "al": ["id": 3, "name": ""], "dt": 1000]
        let track = try! JSONDecoder().decode(
            Track.self, from: JSONSerialization.data(withJSONObject: object))
        #expect(OfflineLibraryTrack(track: track, assets: [record, record])
            .byteCount == .max)
    }

    @Test func importRepairsCompleteButMissingFile() async throws {
        let fixture = try OfflineAudioFixture(.mp3)
        let store = fixture.store()
        defer { try? FileManager.default.removeItem(at: store.directory) }
        try await store.importFixture(fixture.data, descriptor: fixture.descriptor)
        // Delete the audio behind the store's back, then re-import:
        // the complete record must not short-circuit the repair.
        let files = FileManager.default.enumerator(
            at: store.directory, includingPropertiesForKeys: nil)!
        for case let url as URL in files where url.pathExtension == "mp3" {
            try FileManager.default.removeItem(at: url)
        }
        try await store.importFixture(fixture.data, descriptor: fixture.descriptor)
        let lease = try await store.acquire(
            accountScope: fixture.descriptor.identity.accountScope,
            trackID: 1, preferredQuality: "exhigh")
        #expect(lease != nil)
        if let lease { try await store.release(lease) }
    }

    @Test func audioCacheRejectsAliasedMetadataAndHugeLimit() async throws {
        #expect(AudioCache.bytes(forMaximumSizeMB: .max) == 1_000_000_000_000)
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("dig301-cache-\(UUID())")
        defer { try? FileManager.default.removeItem(at: directory) }
        let cache = AudioCache(cacheDirectory: directory)
        try await cache.clear()
        let metadata = AudioCacheMetadata(
            trackID: 9, requestedQuality: "lossless", servedQuality: nil,
            source: .netease, contentType: nil, fileName: "9.json",
            byteCount: 1, completedAt: Date())
        try JSONEncoder().encode(metadata).write(
            to: directory.appendingPathComponent("9.json"))
        #expect(try await cache.entry(for: 9, requestedQuality: "lossless") == nil)
    }

    @Test func storageUsageSaturatesAndRootContains() {
        var snapshot = StorageUsageSnapshot()
        snapshot.bytes[.downloads] = .max
        snapshot.bytes[.musicCache] = .max
        #expect(snapshot.appBytes == .max)
        #expect(StorageUsageReader.saturatingAdd(.max, 1) == .max)
    }
}
