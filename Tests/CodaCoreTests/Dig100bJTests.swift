import Foundation
import Testing
@testable import CodaCore

/// Dig 91-100 (settings / onboarding / macOS / CarPlay / storage /
/// about / shortcuts / sync-settings edges), second round.
@Suite("Dig100b J edges")
struct Dig100bJTests {

    // Pass 91: settings normalization
    @Test func ambientIntensityNormalizationRejectsNonFinite() {
        #expect(SettingsManager.normalizedAmbientBackgroundIntensity(.nan) == 1)
        #expect(SettingsManager.normalizedAmbientBackgroundIntensity(.infinity) == 1)
        #expect(SettingsManager.normalizedAmbientBackgroundIntensity(0.1) == 0.5)
        #expect(SettingsManager.normalizedAmbientBackgroundIntensity(9) == 1.5)
        #expect(SettingsManager.normalizedAmbientBackgroundIntensity(1.2) == 1.2)
    }

    @Test func cacheSizeNormalizationRoundsToStep() {
        #expect(SettingsManager.normalizedAudioCacheSizeMB(150) == 200)
        #expect(SettingsManager.normalizedAudioCacheSizeMB(149) == 100)
        #expect(SettingsManager.normalizedAudioCacheSizeMB(-5) == 100)
        #expect(SettingsManager.normalizedAudioCacheSizeMB(99_999) == 10_000)
    }

    // Pass 95: storage edges
    @Test func onlyRealCachesAreDeletable() {
        #expect(StorageItem.cache(.musicCache).isDeletable)
        #expect(StorageItem.cache(.imageCache).isDeletable)
        #expect(!StorageItem.cache(.downloads).isDeletable)
        #expect(!StorageItem.cache(.appData).isDeletable)
    }

    @Test func negativeCacheUsageFormatsAsZero() {
        #expect(CacheUsage(bytes: -42).formatted == CacheUsage.zero.formatted)
    }

    @Test func automaticLimitIgnoresCacheBytesAndReserve() {
        #expect(AutomaticCacheLimit.megabytes(freeBytes: 500_000_000, cacheBytes: 0) == 0)
        #expect(AutomaticCacheLimit.megabytes(freeBytes: 10_000_000_000, cacheBytes: 9_000_000_000) == 256)
    }

    @Test func temporaryCleanerKeepsFreshEmptyDirectories() throws {
        let base = FileManager.default.temporaryDirectory
            .appendingPathComponent("coda-dig100bj-\(UUID())")
        let fresh = base.appendingPathComponent("staging")
        let stale = base.appendingPathComponent("abandoned")
        try FileManager.default.createDirectory(at: fresh, withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: stale, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: base) }
        let past = Date().addingTimeInterval(-7_200)
        try FileManager.default.setAttributes([.modificationDate: past], ofItemAtPath: stale.path)
        _ = TemporaryFileCleaner.purgeStale(root: base, sparing: [])
        #expect(FileManager.default.fileExists(atPath: fresh.path))
        #expect(!FileManager.default.fileExists(atPath: stale.path))
    }

    @Test func storageRemoveDoesNotEmptySymlinkTarget() throws {
        let base = FileManager.default.temporaryDirectory
            .appendingPathComponent("coda-dig100bj-link-\(UUID())")
        let target = base.appendingPathComponent("target")
        try FileManager.default.createDirectory(at: target, withIntermediateDirectories: true)
        let precious = target.appendingPathComponent("keep.txt")
        try Data([1]).write(to: precious)
        let link = base.appendingPathComponent("Analysis")
        try FileManager.default.createSymbolicLink(at: link, withDestinationURL: target)
        defer { try? FileManager.default.removeItem(at: base) }
        let failed = StorageSpaceModel.remove([link])
        #expect(!failed)
        #expect(FileManager.default.fileExists(atPath: precious.path))
        #expect(!FileManager.default.fileExists(atPath: link.path))
    }

    // Pass 96: about / release checking
    @Test func aboutURLsRejectMalformedRepository() {
        #expect(AppAboutInfo.pagesURL(for: "owner//repo") == nil)
        #expect(AppAboutInfo.pagesURL(for: "/repo") == nil)
        #expect(AppAboutInfo.pagesURL(for: "Owner/Repo")?.absoluteString
                == "https://owner.github.io/Repo/")
        let info = AppAboutInfo(bundle: Bundle(for: Dig100bJToken.self),
                                repository: "owner/repo name")
        #expect(info.fileURL("ThirdPartyNotices/README.md")?.absoluteString
                == "https://github.com/owner/repo%20name/blob/main/ThirdPartyNotices/README.md")
    }

    @Test func noticeParserHandlesSubheadingsAndParenthesizedLicense() {
        let markdown = """
        ## 1. 主组

        | 仓库 | 许可证 |
        | --- | --- |
        | [a/b](https://example.com/b) | (MIT OR Apache-2.0) |

        ### 子组

        | 仓库 | **许可证** |
        | --- | --- |
        | c\\|d | MIT |
        """
        let groups = ThirdPartyNotices.parse(markdown)
        #expect(groups.map(\.title) == ["主组", "子组"])
        #expect(groups[0].entries.first?.license == "(MIT OR Apache-2.0)")
        #expect(groups[1].entries.first?.name == "c|d")
        #expect(groups[1].entries.first?.license == "MIT")
    }

    @Test func versionCompareIgnoresPrereleaseAndBuildSuffixes() {
        #expect(!ReleaseChecker.isNewer("2.0.0-beta.1", than: "2.0.0"))
        #expect(!ReleaseChecker.isNewer("v1.0.0+42", than: "1.0.0"))
        #expect(ReleaseChecker.isNewer("V1.2.1", than: "1.2.0"))
        #expect(ReleaseChecker.isNewer(" 1.10 ", than: "1.9.9"))
        #expect(!ReleaseChecker.isNewer("1.0", than: "1.0.0"))
    }

    @Test func releaseParsingPicksPhoneIPAAndRejectsDrafts() throws {
        func response(_ code: Int) -> HTTPURLResponse {
            HTTPURLResponse(url: URL(string: "https://api.github.com")!,
                            statusCode: code, httpVersion: nil, headerFields: nil)!
        }
        let payload = Data("""
        {"tag_name":"V2.0","html_url":"https://github.com/o/r/releases/v2",
         "assets":[
           {"name":"imun-tvos.ipa","browser_download_url":"https://example.com/tv.ipa"},
           {"name":"imun.ipa","browser_download_url":"https://example.com/phone.ipa"}]}
        """.utf8)
        let release = try ReleaseChecker.parseLatest(data: payload, response: response(200))
        #expect(release.version == "2.0")
        #expect(release.ipaURL?.absoluteString == "https://example.com/phone.ipa")

        let draft = Data("""
        {"tag_name":"v3","html_url":"https://github.com/o/r","draft":true,"assets":[]}
        """.utf8)
        #expect(throws: ReleaseChecker.UpdateError.self) {
            try ReleaseChecker.parseLatest(data: draft, response: response(200))
        }
        #expect(throws: ReleaseChecker.UpdateError.self) {
            try ReleaseChecker.parseLatest(data: Data(), response: response(403))
        }
    }
}

private final class Dig100bJToken {}

#if os(macOS)
@MainActor
private final class Dig100bJRegistry: GlobalShortcutRegistry {
    func registerForAction(_ action: ShortcutAction, shortcut: UserShortcut)
        -> GlobalHotKeyRegistrationResult { .registered }
    func unregister(action: ShortcutAction) {}
}

@Suite("Dig100b J shortcuts")
@MainActor
struct Dig100bJShortcutTests {
    @Test func duplicateCombinationIsRejected() throws {
        let suite = "coda-dig100bj-\(UUID())"
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let manager = ShortcutManager(userDefaults: defaults, hotKeys: Dig100bJRegistry())
        // ⇧⌘S is cycleQueueOrder's default; recording it as "S" must
        // still collide.
        #expect(throws: ShortcutSettingsError.self) {
            try manager.setShortcut(
                UserShortcut(key: "S", modifiers: [.command, .shift]),
                for: .toggleLike, isGlobal: false)
        }
    }

    @Test func unknownStoredActionDoesNotResetEverything() throws {
        let suite = "coda-dig100bj-\(UUID())"
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        // The shipped spelling: Dictionary's alternating array.
        let json = """
        {"app":["nextTrack",{"key":"j","modifiers":{"rawValue":1}},
                "futureAction",{"key":"x","modifiers":{"rawValue":1}}],
         "global":[]}
        """
        defaults.set(Data(json.utf8), forKey: ShortcutManager.bindingsKey)
        let manager = ShortcutManager(userDefaults: defaults, hotKeys: Dig100bJRegistry())
        #expect(manager.shortcut(for: .nextTrack, isGlobal: false).key == "j")
        // Missing actions fall back to their defaults in the stored
        // bindings too, so the local monitor can fire them.
        #expect(manager.appShortcuts[.volumeUp] == ShortcutAction.volumeUp.defaultShortcut)
    }

    @Test func multiCharacterKeyDoesNotCrashMenuShortcut() {
        #expect(UserShortcut(key: "ab", modifiers: [.command]).keyboardShortcut == nil)
        #expect(UserShortcut(key: "a", modifiers: [.command]).keyboardShortcut != nil)
    }

    @Test func shiftedSymbolsAndCorrectedKeyCodesResolve() {
        #expect(resolveKeyCode("!") == resolveKeyCode("1"))
        #expect(resolveKeyCode("|") == 42)
        #expect(resolveKeyCode("\\") == 42)
        #expect(resolveKeyCode(",") == 43)
        #expect(resolveKeyCode("/") == 44)
        #expect(resolveKeyCode("[") == 33)
    }
}
#endif
