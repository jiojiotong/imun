import Foundation
import Testing
@testable import CodaCore

/// Dig passes 91-100 (settings / macOS / CarPlay), third round.
/// CarPlay template/store cases live in CodaIOSCoreTests.
@Suite @MainActor
struct Dig100cJTests {

    // 91: wrong-plist-type stored settings keep the user's choice.
    @Test func storedSettingValuesAcceptStringSpellings() {
        #expect(SettingsManager.storedInt("2000") == 2000)
        #expect(SettingsManager.storedInt("2000.9") == 2000)
        #expect(SettingsManager.storedInt(NSNumber(value: 500)) == 500)
        #expect(SettingsManager.storedInt("1e20") == nil)
        #expect(SettingsManager.storedInt("abc") == nil)
        #expect(SettingsManager.storedInt(nil) == nil)
        #expect(SettingsManager.storedBool("false") == false)
        #expect(SettingsManager.storedBool("YES") == true)
        #expect(SettingsManager.storedBool(NSNumber(value: 0)) == false)
        #expect(SettingsManager.storedBool("maybe") == nil)
        #expect(SettingsManager.storedDouble("1.25") == 1.25)
        #expect(SettingsManager.storedDouble(NSNumber(value: 2)) == 2)
    }

    // 92: a newer peer's unknown values must not poison sync.
    @Test func unknownSyncedValuesAreSkippedNotFatal() throws {
        let settings = SettingsManager.shared
        let oldQuality = settings.audioQuality
        let oldTranslation = settings.showLyricsTranslation
        let oldIntensity = settings.mainWindowAmbientBackgroundIntensity
        defer {
            settings.audioQuality = oldQuality
            settings.showLyricsTranslation = oldTranslation
            settings.mainWindowAmbientBackgroundIntensity = oldIntensity
        }
        let revision = SyncRevision(counter: 9_999, deviceID: UUID())
        settings.applySyncPreferences(SyncedPreferences(fields: [
            SettingsManager.Keys.quality: .init(value: .string("spatial2"), revision: revision),
            SettingsManager.Keys.annotation: .init(value: .string("pinyin"), revision: revision),
            SettingsManager.Keys.showTranslation: .init(value: .boolean(!oldTranslation), revision: revision),
            // Out of this build's range: clamps instead of throwing.
            SettingsManager.Keys.mainWindowAmbientBackgroundIntensity:
                .init(value: .number(9), revision: revision),
        ]))
        #expect(settings.audioQuality == oldQuality)
        #expect(settings.showLyricsTranslation == !oldTranslation)
        #expect(settings.mainWindowAmbientBackgroundIntensity
            == SettingsManager.mainWindowAmbientBackgroundIntensityRange.upperBound)
        // A wrong-typed field is skipped, not fatal (dig500):
        // throwing poisoned every preferences sync forever.
        settings.applySyncPreferences(SyncedPreferences(fields: [
            SettingsManager.Keys.quality: .init(value: .boolean(true), revision: revision),
        ]))
        #expect(settings.audioQuality == oldQuality)
    }

    // 98: storage deletion reports listing failures and removes
    // dangling symlinks instead of claiming success.
    @Test func storageRemoveIsHonestAboutFailures() throws {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent("dig100c-\(UUID())", isDirectory: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer {
            try? FileManager.default.setAttributes(
                [.posixPermissions: 0o755], ofItemAtPath: root.path)
            try? FileManager.default.removeItem(at: root)
        }
        let dangling = root.appendingPathComponent("dangling")
        try FileManager.default.createSymbolicLink(
            at: dangling, withDestinationURL: root.appendingPathComponent("gone"))
        #expect(StorageSpaceModel.remove([dangling]) == false)
        #expect(!FileManager.default.fileExists(atPath: dangling.path))
        #expect((try? dangling.resourceValues(forKeys: [.isSymbolicLinkKey]))?.isSymbolicLink != true)

        if getuid() != 0 {
            let locked = root.appendingPathComponent("locked", isDirectory: true)
            try FileManager.default.createDirectory(at: locked, withIntermediateDirectories: true)
            try Data("x".utf8).write(to: locked.appendingPathComponent("file"))
            try FileManager.default.setAttributes(
                [.posixPermissions: 0o000], ofItemAtPath: locked.path)
            defer {
                try? FileManager.default.setAttributes(
                    [.posixPermissions: 0o755], ofItemAtPath: locked.path)
            }
            #expect(StorageSpaceModel.remove([locked]) == true)
        }
    }

    // 100: flat custom presets do not switch the EQ on; deleting
    // the selected curve falls to another curve, deleting flat
    // does not switch anything on.
    @Test func equalizerFlatAndDeleteSemantics() throws {
        let suite = "coda-dig100c-eq-\(UUID())"
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let eq = EqualizerSettings(defaults: defaults)
        #expect(eq.saveCustomPreset(named: "平坦副本"))
        #expect(eq.configuration.enabled == false)
        #expect(eq.activePresetName == "关闭")

        eq.select(.rock)
        #expect(eq.configuration.enabled)
        eq.deletePreset(id: EqualizerPreset.rock.id)
        #expect(eq.selectedPresetID != EqualizerPreset.flat.id)
        #expect(eq.configuration.enabled)

        eq.select(.flat)
        #expect(eq.configuration.enabled == false)
        eq.deletePreset(id: EqualizerPreset.flat.id)
        #expect(eq.configuration.enabled == false)
    }

    #if os(macOS)
    // 93: reserved combinations and unmodified global keys.
    @Test func shortcutGuardsRejectReservedAndBareGlobalKeys() throws {
        #expect(ShortcutManager.isReservedCombination(
            UserShortcut(key: "q", modifiers: [.command])))
        #expect(ShortcutManager.isReservedCombination(
            UserShortcut(key: "Q", modifiers: [.command, .shift])))
        #expect(ShortcutManager.isReservedCombination(
            UserShortcut(key: ",", modifiers: [.command])))
        #expect(!ShortcutManager.isReservedCombination(
            UserShortcut(key: "q", modifiers: [.command, .option])))
        #expect(!ShortcutManager.canRegisterGlobally(
            UserShortcut(key: " ", modifiers: [])))
        #expect(!ShortcutManager.canRegisterGlobally(
            UserShortcut(key: "a", modifiers: [])))
        #expect(ShortcutManager.canRegisterGlobally(
            UserShortcut(key: "\u{F704}", modifiers: [])))
        #expect(ShortcutManager.canRegisterGlobally(
            UserShortcut(key: "a", modifiers: [.control])))

        let suite = "coda-dig100c-shortcuts-\(UUID())"
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let manager = ShortcutManager(
            userDefaults: defaults, hotKeys: Dig100cRegistryFixture())
        #expect(throws: ShortcutSettingsError.reservedShortcut) {
            try manager.setShortcut(
                UserShortcut(key: "q", modifiers: [.command]),
                for: .nextTrack, isGlobal: false)
        }
        #expect(throws: ShortcutSettingsError.invalidShortcut) {
            try manager.setShortcut(
                UserShortcut(key: " ", modifiers: []),
                for: .togglePlayPause, isGlobal: true)
        }
        // App-scope unmodified Space remains the play/pause default.
        try manager.setShortcut(
            UserShortcut(key: " ", modifiers: []),
            for: .togglePlayPause, isGlobal: false)
    }

    // 94: Sparkle configuration must be actually usable.
    @Test func updaterConfigurationValidation() {
        let key = Data(repeating: 0, count: 32).base64EncodedString()
        #expect(UpdaterManager.isUsableConfiguration(
            feed: "https://example.com/appcast.xml", publicKey: key))
        #expect(!UpdaterManager.isUsableConfiguration(
            feed: "https://", publicKey: key))
        #expect(!UpdaterManager.isUsableConfiguration(
            feed: "http://example.com/appcast.xml", publicKey: key))
        #expect(!UpdaterManager.isUsableConfiguration(
            feed: "https://example.com/appcast.xml", publicKey: "not-a-key"))
        #expect(!UpdaterManager.isUsableConfiguration(
            feed: "$(SUFeedURL)", publicKey: key))
        #expect(!UpdaterManager.isUsableConfiguration(feed: nil, publicKey: key))
    }
    #endif
}

#if os(macOS)
@MainActor
private final class Dig100cRegistryFixture: GlobalShortcutRegistry {
    func registerForAction(
        _ action: ShortcutAction, shortcut: UserShortcut
    ) -> GlobalHotKeyRegistrationResult { .registered }
    func unregister(action: ShortcutAction) {}
}
#endif
