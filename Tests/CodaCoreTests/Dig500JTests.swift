import Foundation
import Testing
@testable import CodaCore

/// Dig passes 451-500 (settings / macOS / CarPlay / sync logic).
/// CarPlay template cases live in CodaIOSCoreTests.
@Suite @MainActor
struct Dig500JTests {

    // 451-453: hand-edited stored values with padding / non-finite
    // spellings read as the choice (or absent), never as poison.
    @Test func storedValuesTrimAndRejectNonFinite() {
        #expect(SettingsManager.storedBool(" true ") == true)
        #expect(SettingsManager.storedBool(" No\n") == false)
        #expect(SettingsManager.storedInt(" 2000 ") == 2000)
        #expect(SettingsManager.storedDouble(" 1.25 ") == 1.25)
        #expect(SettingsManager.storedDouble("nan") == nil)
        #expect(SettingsManager.storedDouble("inf") == nil)
        #expect(SettingsManager.storedDouble(NSNumber(value: Double.nan)) == nil)
    }

    // 463-465: shifted-symbol spellings are one physical combo.
    #if os(macOS)
    @Test func shiftedSymbolMatchKeyCanonicalizes() {
        #expect(UserShortcut(key: "!", modifiers: [.shift]).matchKey
            == UserShortcut(key: "1", modifiers: [.shift]).matchKey)
        #expect(UserShortcut.canonicalMatchKey("S") == "s")
        #expect(UserShortcut.canonicalMatchKey("!") == "1")
    }
    #endif

    // 472: a release whose only IPA is tvOS/debug offers no
    // direct install instead of handing over the wrong binary.
    @Test func excludedOnlyIPAIsNotOffered() throws {
        let json = """
        {"tag_name":"v9.9.9","html_url":"https://example.com/r","assets":[
          {"name":"imun-tvos.ipa","browser_download_url":"https://example.com/t.ipa"},
          {"name":"imun-debug.ipa","browser_download_url":"https://example.com/d.ipa"}]}
        """
        let response = try #require(HTTPURLResponse(
            url: URL(string: "https://api.github.com")!, statusCode: 200,
            httpVersion: nil, headerFields: nil))
        let release = try ReleaseChecker.parseLatest(data: Data(json.utf8), response: response)
        #expect(release.ipaURL == nil)
    }

    // 490: wrong-typed / non-finite synced fields are skipped,
    // unrelated fields in the same record still apply.
    @Test func wrongTypedSyncedFieldsAreSkippedNotFatal() {
        let settings = SettingsManager.shared
        let oldQuality = settings.audioQuality
        let oldTranslation = settings.showLyricsTranslation
        let oldIntensity = settings.mainWindowAmbientBackgroundIntensity
        defer {
            settings.audioQuality = oldQuality
            settings.showLyricsTranslation = oldTranslation
            settings.mainWindowAmbientBackgroundIntensity = oldIntensity
        }
        let revision = SyncRevision(counter: 9_998, deviceID: UUID())
        settings.applySyncPreferences(SyncedPreferences(fields: [
            SettingsManager.Keys.quality: .init(value: .boolean(true), revision: revision),
            SettingsManager.Keys.mainWindowAmbientBackgroundIntensity:
                .init(value: .number(.nan), revision: revision),
            SettingsManager.Keys.showTranslation: .init(value: .boolean(!oldTranslation), revision: revision),
        ]))
        #expect(settings.audioQuality == oldQuality)
        #expect(settings.mainWindowAmbientBackgroundIntensity == oldIntensity)
        #expect(settings.showLyricsTranslation == !oldTranslation)
    }

    // 492: one device's invalid latest checkpoint does not block
    // other devices' handoffs or this device's publication.
    @Test func invalidPlaybackPeerIsIsolated() async throws {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent("dig500-playback-\(UUID())")
        defer { try? FileManager.default.removeItem(at: root) }
        let repository = SyncRepository()
        let connection = UUID()
        _ = try await repository.connect(to: root, connectionID: connection)
        let track = try JSONDecoder().decode(
            Track.self, from: Data(#"{"id":1,"name":"Fixture"}"#.utf8))
        func checkpoint(progress: Double) -> PlaybackCheckpoint {
            PlaybackCheckpoint(accountID: 42, queueRevision: UUID(), currentIndex: 0,
                               currentTrack: track, progress: progress, repeatMode: "off")
        }
        let good = UUID(), bad = UUID()
        try await repository.write(
            SyncRecord(revision: .init(counter: 5, deviceID: good),
                       deviceName: "Good", payload: checkpoint(progress: 3)),
            domain: .playback, connectionID: connection)
        try await repository.write(
            SyncRecord(revision: .init(counter: 6, deviceID: bad),
                       deviceName: "Bad", payload: checkpoint(progress: -1)),
            domain: .playback, connectionID: connection)
        let result = try await repository.readPlayback(connectionID: connection)
        #expect(result.records.map(\.id) == [good])
        #expect(result.counter == 6)
        await repository.disconnect(connectionID: connection)
    }

    // 497: a near-max peer counter cannot poison the local clock.
    @Test func revisionClockSurvivesPoisonedCounter() throws {
        let suite = "dig500-clock-\(UUID())"
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let clock = SyncRevisionClock(defaults: defaults, deviceID: UUID(), deviceName: "Local")
        clock.observe(UInt64.max)
        let revision = try clock.nextRevision()
        #expect(revision.counter <= (1 << 62) + 1)
        clock.persistCounter()
        let restored = SyncRevisionClock(defaults: defaults, deviceID: UUID(), deviceName: "Local")
        #expect(try restored.nextRevision().counter == revision.counter + 1)
    }
}
