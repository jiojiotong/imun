import Foundation
import Testing
@testable import CodaCore

@Suite("Custom source tests")
struct CustomSourceTests {
    /// A self-contained script: no network, but it exercises init, the request
    /// event, timers and the crypto/buffer helpers.
    private static let script = #"""
    /**
     * @name Fixture Source
     * @description For tests
     * @version 1.2.0
     * @author Coda
     */
    const { EVENT_NAMES, on, send, utils } = globalThis.lx
    on(EVENT_NAMES.request, ({ source, action, info }) => new Promise((resolve, reject) => {
      if (action !== 'musicUrl') return reject(new Error('unsupported'))
      setTimeout(() => {
        const md5 = utils.crypto.md5('abc')
        const b64 = utils.buffer.bufToString(utils.buffer.from('音源'), 'base64')
        const back = utils.buffer.bufToString(utils.buffer.from(b64, 'base64'), 'utf8')
        resolve(`https://example.com/${source}/${info.musicInfo.songmid}?q=${info.type}&md5=${md5}&b64=${encodeURIComponent(b64)}&back=${encodeURIComponent(back)}`)
      }, 5)
    }))
    send(EVENT_NAMES.inited, {
      sources: {
        wy: { name: 'wy', type: 'music', actions: ['musicUrl'], qualitys: ['128k', '320k', 'flac'] },
        kw: { name: 'kw', type: 'music', actions: ['musicUrl'], qualitys: ['128k'] },
        tx: { name: 'tx', type: 'lyric', actions: ['lyric'], qualitys: [] },
      },
    })
    """#

    @Test func readsTheScriptHeader() {
        let header = CustomSourceStore.header(of: Self.script)
        #expect(header["name"] == "Fixture Source")
        #expect(header["version"] == "1.2.0")
        #expect(header["author"] == "Coda")
        #expect(CustomSourceStore.header(of: "const a = 1 /* @name Late */").isEmpty)
    }

    @Test func runsAnLXScript() async throws {
        let runtime = LXScriptRuntime(name: "fixture")
        defer { runtime.close() }
        let capabilities = try await runtime.load(script: Self.script, info: ["name": "Fixture Source"])
        #expect(capabilities == ["wy": ["128k", "320k", "flac"], "kw": ["128k"]])
        let address = try await runtime.musicURL(platform: "wy", quality: "flac", musicInfo: ["songmid": "42"])
        let url = try #require(URLComponents(string: address))
        #expect(url.path == "/wy/42")
        let query = Dictionary(uniqueKeysWithValues: (url.queryItems ?? []).map { ($0.name, $0.value ?? "") })
        #expect(query["q"] == "flac")
        #expect(query["md5"] == "900150983cd24fb0d6963f7d28e17f72")
        #expect(query["b64"] == Data("音源".utf8).base64EncodedString())
        #expect(query["back"] == "音源")
    }

    @Test func reportsScriptErrors() async {
        let runtime = LXScriptRuntime(name: "broken")
        defer { runtime.close() }
        await #expect(throws: LXScriptRuntime.RuntimeError.self) {
            _ = try await runtime.load(script: "throw new Error('boom')", info: [:])
        }
    }

    @Test func picksTheClosestDeclaredTier() {
        let declared = ["128k", "320k", "flac"]
        #expect(CustomUnblockSource.token(for: .standard, declared: declared) == "128k")
        #expect(CustomUnblockSource.token(for: .exhigh, declared: declared) == "320k")
        #expect(CustomUnblockSource.token(for: .hires, declared: declared) == "flac")
        #expect(CustomUnblockSource.token(for: .lossless, declared: ["320k"]) == "320k")
        #expect(CustomUnblockSource.token(for: .standard, declared: ["flac"]) == "flac")
        #expect(CustomUnblockSource.token(for: .lossless, declared: []) == "flac")
    }

    @Test func automaticPlaybackPrefersLosslessBeforeFallbacks() {
        #expect(CustomUnblockSource.tokensForStandardPreference(declared: ["128k", "320k", "flac", "flac24bit"]) == ["flac", "flac24bit", "320k", "128k"])
        #expect(CustomUnblockSource.tokensForStandardPreference(declared: ["128k", "320k"]) == ["320k", "128k"])
        #expect(CustomUnblockSource.tokensForStandardPreference(declared: ["flac"]) == ["flac"])
    }

    @Test func triesTheTracksOwnPlatformFirst() {
        let declared: LXScriptRuntime.Capabilities = ["wy": [], "tx": [], "kg": [], "kw": []]
        func query(_ origin: MusicProvider) -> UnblockQuery {
            UnblockQuery(origin: origin, title: "歌", artists: ["歌手"], album: "", durationMS: 0)
        }
        #expect(CustomUnblockSource.platforms(for: query(.qq), declared: declared) == ["tx", "wy", "kg", "kw"])
        #expect(CustomUnblockSource.platforms(for: query(.qishui), declared: declared) == ["wy", "tx", "kg", "kw"])
        #expect(CustomUnblockSource.platforms(for: query(.netease), declared: ["kg": []]) == ["kg"])
    }

    @Test func tierDeadlinesBoundHangingBackends() {
        // Sized to the logged winner (<600ms in production), not to
        // the hanging dead sources: flac 1.6 / flac24 0.8 / 320k 1.4
        // / 128k 1.0. Every tier hands over well inside the resolver
        // cap instead of draining to the script call timeout.
        #expect(CustomUnblockSource.tierDeadline(rank: 0) == 1.6)
        #expect(CustomUnblockSource.tierDeadline(rank: 1) == 0.8)
        #expect(CustomUnblockSource.tierDeadline(rank: 2) == 1.4)
        #expect(CustomUnblockSource.tierDeadline(rank: 3) == 1.0)
        let total = (0...3).map { CustomUnblockSource.tierDeadline(rank: $0) }.reduce(0, +)
        #expect(abs(total - 4.8) < 0.001)
        #expect(total < UnblockResolver.musicSourceTimeout)
        // The other race timings shrank with the deadlines.
        #expect(CustomUnblockSource.waveDelay == 0.6)
        #expect(CustomUnblockSource.loadDeadline == 1.5)
    }

    @Test func waveDelayStartsLastWinnerAndFirstSourcesImmediately() {
        #expect(CustomUnblockSource.waveDelay(sourceOrder: 0, isLastWinner: false) == 0)
        #expect(CustomUnblockSource.waveDelay(sourceOrder: 3, isLastWinner: false) == 0)
        #expect(CustomUnblockSource.waveDelay(sourceOrder: 14, isLastWinner: true) == 0)
        #expect(CustomUnblockSource.waveDelay(sourceOrder: 14, isLastWinner: false) == CustomUnblockSource.waveDelay)
    }

    @Test func healthScoreCapsBothCounts() {
        #expect(CustomUnblockSource.healthScore(successes: 0, failures: 0) == 0)
        #expect(CustomUnblockSource.healthScore(successes: 3, failures: 0) == 6)
        #expect(CustomUnblockSource.healthScore(successes: 0, failures: 6) == -6)
        #expect(CustomUnblockSource.healthScore(successes: 2, failures: 3) == 1)
        // Capped: a long-dead source is not buried forever, and a
        // long-proven one does not become untouchable.
        let cap = CustomUnblockSource.sourceHealthCountCap
        #expect(CustomUnblockSource.healthScore(successes: 10_000, failures: 0) == cap * 2)
        #expect(CustomUnblockSource.healthScore(successes: 0, failures: 10_000) == -cap)
        #expect(CustomUnblockSource.healthScore(successes: 10_000, failures: 10_000) == cap)
    }

    @Test func healthOrderRacesProvenSourcesFirstAndSinksChronicFailures() {
        // Server order: chronic failure, unproven, proven winner,
        // unproven, mild failure. Proven first, chronic last, ties
        // keep server order.
        let scores = [-6, 0, 6, 0, -2]
        #expect(CustomUnblockSource.healthOrder(scores: scores) == [2, 1, 3, 4, 0])
        #expect(CustomUnblockSource.healthOrder(scores: []) == [])
        #expect(CustomUnblockSource.healthOrder(scores: [0, 0, 0]) == [0, 1, 2])
    }

    @Test func identityKeywordsCleanTitleAndCredits() {
        #expect(CustomUnblockSource.identityKeywords(title: "晴天 (Live)", artists: ["周杰伦"])
            == ["晴天 周杰伦", "晴天", "晴天 (Live)"])
        // A pre-split joined credit searches with the first artist.
        #expect(CustomUnblockSource.identityKeywords(title: "屋顶", artists: ["周杰伦 / 温岚"])
            == ["屋顶 周杰伦", "屋顶"])
        #expect(CustomUnblockSource.identityKeywords(title: "晴天", artists: []) == ["晴天"])
    }

    @Test func artistMatchesAcrossJoinStyles() {
        #expect(CustomUnblockSource.artistMatches(want: ["周杰伦", "温岚"], hit: "周杰伦、温岚"))
        #expect(CustomUnblockSource.artistMatches(want: ["周杰伦"], hit: "周杰伦 / 温岚"))
        #expect(CustomUnblockSource.artistMatches(want: ["AC/DC"], hit: "AC/DC"))
        #expect(!CustomUnblockSource.artistMatches(want: ["周杰伦"], hit: "林俊杰"))
        #expect(!CustomUnblockSource.artistMatches(want: [], hit: "周杰伦"))
    }

    @Test func identityPickPrefersArtistMatchOnAnotherPlatform() {
        func hit(_ platform: String, _ id: String, _ artist: String) -> SourcedTrack {
            SourcedTrack(title: "屋顶", artist: artist, album: "", durationMS: 0,
                         platform: platform, platformSongID: id, sourceName: "fixture", pictureURL: nil, meta: [:])
        }
        let hits = [hit("tx", "wrong", "别人"), hit("kg", "right", "周杰伦、温岚")]
        #expect(CustomUnblockSource.identityPick(hits: hits, title: "屋顶 (Live)", artists: ["周杰伦", "温岚"])?.platformSongID == "right")
        #expect(CustomUnblockSource.identityPick(hits: [hit("tx", "x", "别人")], title: "别的歌", artists: ["周杰伦"]) == nil)
    }

    @Test @MainActor func importsReplaceSourcesWithTheSameName() async throws {
        let file = FileManager.default.temporaryDirectory.appendingPathComponent("custom-sources-\(UUID().uuidString).json")
        defer { try? FileManager.default.removeItem(at: file) }
        let store = CustomSourceStore(fileURL: file)
        let first = try await store.importScript(Data(Self.script.utf8), fileName: "fixture.js")
        let second = try await store.importScript(Data(Self.script.utf8), fileName: "fixture.js")
        #expect(store.sources.count == 1)
        #expect(first.id == second.id)
        #expect(store.sources[0].capabilities?["wy"] == ["128k", "320k", "flac"])
        #expect(CustomSourceStore(fileURL: file).sources.map(\.name) == ["Fixture Source"])
        await #expect(throws: CustomSourceStore.ImportError.self) {
            _ = try await store.importScript(Data("hello".utf8), fileName: "x.txt")
        }
        store.remove(first.id)
        #expect(store.sources.isEmpty)
    }

    @Test @MainActor func clipboardExportRoundTrips() async throws {
        let first = FileManager.default.temporaryDirectory.appendingPathComponent("custom-sources-\(UUID().uuidString).json")
        let second = FileManager.default.temporaryDirectory.appendingPathComponent("custom-sources-\(UUID().uuidString).json")
        defer {
            try? FileManager.default.removeItem(at: first)
            try? FileManager.default.removeItem(at: second)
        }
        let source = CustomSourceStore(fileURL: first)
        let imported = try await source.importScript(Data(Self.script.utf8), fileName: "fixture.js")
        let untitled = "const { EVENT_NAMES, send } = globalThis.lx\nsend(EVENT_NAMES.inited, { sources: {} })"
        try await source.importScript(Data(untitled.utf8), fileName: "我的音源.js")
        source.setEnabled(imported.id, false)
        let exported = try source.exportData()

        let target = CustomSourceStore(fileURL: second)
        #expect(try await target.importData(exported) == 2)
        #expect(target.sources.map(\.name) == ["Fixture Source", "我的音源"])
        #expect(target.sources.map(\.isEnabled) == [false, true])
        // A pasted script imports as one source.
        #expect(try await target.importData(Self.script) == 1)
        #expect(target.sources.count == 2)
        await #expect(throws: CustomSourceStore.ImportError.self) { _ = try await target.importData("   ") }
    }

    @Test @MainActor func legacySourcesFileWithoutManagedIDStillLoads() throws {
        let file = FileManager.default.temporaryDirectory.appendingPathComponent("custom-sources-legacy-\(UUID().uuidString).json")
        defer { try? FileManager.default.removeItem(at: file) }
        // Shape written before `managedID` existed: no managedID key.
        let legacy = #"[{"id":"old-1","name":"Old Source","summary":"","version":"1","author":"","homepage":"","script":"lx musicUrl","isEnabled":true,"importedAt":700000000}]"#
        try Data(legacy.utf8).write(to: file)
        let store = CustomSourceStore(fileURL: file)
        #expect(store.sources.count == 1)
        #expect(store.sources[0].managedID == nil)
        #expect(store.sources[0].name == "Old Source")
    }

    /// A store in its own directory, so the local-source backup file
    /// `syncManagedSources` writes next to `sources.json` is isolated.
    @MainActor
    private func makeStore() throws -> (store: CustomSourceStore, directory: URL) {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("custom-sources-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        return (CustomSourceStore(fileURL: directory.appendingPathComponent("sources.json")), directory)
    }

    @Test @MainActor func managedSyncClearsLocalSourcesAndBacksThemUp() async throws {
        let (store, directory) = try makeStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let local = try await store.importScript(Data(Self.script.utf8), fileName: "fixture.js")
        #expect(local.name == "Fixture Source")
        #expect(store.supportsSearch[local.id] == false)

        // A successful sync keeps only server sources, in server
        // order, deduplicated; the local source is backed up first.
        store.syncManagedSources([
            .init(managedID: 7, name: "Fixture Source", version: "2", script: "lx musicUrl v1", sourceURL: "https://example.com/a.js"),
            .init(managedID: 7, name: "Duplicate", version: "2", script: "lx musicUrl dup", sourceURL: nil),
            .init(managedID: 9, name: "Second", version: "1", script: "lx musicUrl other", sourceURL: nil),
        ])
        #expect(store.sources.map(\.managedID) == [7, 9])
        #expect(store.sources.map(\.name) == ["Fixture Source", "Second"])
        #expect(store.supportsSearch[local.id] == nil)
        let backupURL = directory.appendingPathComponent("sources-backup.json")
        let backup = try JSONDecoder().decode([CustomSource].self, from: Data(contentsOf: backupURL))
        #expect(backup.map(\.id) == [local.id])
        #expect(backup.first?.script == Self.script)
        let managedUUID = store.sources[0].id

        // Script update keeps the local UUID; a source missing from
        // the list is removed.
        store.syncManagedSources([
            .init(managedID: 7, name: "Fixture Source", version: "3", script: "lx musicUrl v2", sourceURL: nil),
        ])
        #expect(store.sources.map(\.managedID) == [7])
        #expect(store.sources[0].id == managedUUID)
        #expect(store.sources[0].script == "lx musicUrl v2")
        #expect(store.sources[0].version == "3")

        // Managed sources refuse local toggle/delete.
        store.setEnabled(managedUUID, false)
        #expect(store.sources[0].isEnabled)
        store.remove(managedUUID)
        #expect(store.sources.count == 1)

        // Even with an identical managed list, a leftover local
        // source is cleared; the first backup is not overwritten, a
        // timestamped sibling is written instead.
        let firstBackup = try Data(contentsOf: backupURL)
        _ = try await store.importScript(Data(Self.script.utf8), fileName: "fixture.js")
        #expect(store.sources.map(\.managedID) == [7, nil])
        store.syncManagedSources([
            .init(managedID: 7, name: "Fixture Source", version: "3", script: "lx musicUrl v2", sourceURL: nil),
        ])
        #expect(store.sources.map(\.managedID) == [7])
        #expect(try Data(contentsOf: backupURL) == firstBackup)
        let backupFiles = try FileManager.default.contentsOfDirectory(atPath: directory.path)
            .filter { $0.hasPrefix("sources-backup") }
        #expect(backupFiles.count == 2)

        // An empty successful sync removes everything, persisted.
        store.syncManagedSources([])
        #expect(store.sources.isEmpty)
        #expect(CustomSourceStore(fileURL: directory.appendingPathComponent("sources.json")).sources.isEmpty)

        // Logout (`clearManagedSources`) removes managed sources.
        store.syncManagedSources([
            .init(managedID: 7, name: "Fixture Source", version: "3", script: "lx musicUrl v2", sourceURL: nil),
        ])
        #expect(store.sources.count == 1)
        store.clearManagedSources()
        #expect(store.sources.isEmpty)
    }

    @Test @MainActor func managedSyncKeepsLocalSourcesWhenBackupFails() async throws {
        let (store, directory) = try makeStore()
        defer {
            try? FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: directory.path)
            try? FileManager.default.removeItem(at: directory)
        }
        _ = try await store.importScript(Data(Self.script.utf8), fileName: "fixture.js")
        try FileManager.default.setAttributes([.posixPermissions: 0o555], ofItemAtPath: directory.path)
        store.syncManagedSources([
            .init(managedID: 7, name: "Server", version: "1", script: "lx musicUrl v1", sourceURL: nil),
        ])
        // The backup could not be written, so the local source stays
        // for this round instead of being lost.
        #expect(store.sources.map(\.managedID) == [7, nil])
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: directory.path)
        store.syncManagedSources([
            .init(managedID: 7, name: "Server", version: "1", script: "lx musicUrl v1", sourceURL: nil),
        ])
        #expect(store.sources.map(\.managedID) == [7])
        #expect(FileManager.default.fileExists(
            atPath: directory.appendingPathComponent("sources-backup.json").path))
    }

    @Test @MainActor func serverCapabilitiesSeedLabelsUntilScriptLoads() async throws {
        let (store, directory) = try makeStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        let items: [CustomSourceStore.ManagedSource] = [
            .init(managedID: 1, name: "Searchable", version: "1", script: "lx musicUrl a", sourceURL: nil,
                  capabilities: [
                      "wy": .init(actions: ["musicUrl", "search"], qualitys: ["128k", "flac"]),
                      "kw": .init(actions: ["musicUrl"], qualitys: ["128k"]),
                      "tx": .init(actions: ["lyric"], qualitys: []),
                  ]),
            .init(managedID: 2, name: "PlaybackOnly", version: "1", script: "lx musicUrl b", sourceURL: nil,
                  capabilities: ["kg": .init(actions: ["musicUrl"], qualitys: ["320k"])]),
            .init(managedID: 3, name: "Unprobed", version: "1", script: "lx musicUrl c", sourceURL: nil),
        ]
        store.syncManagedSources(items)
        // Only `musicUrl` platforms land in `capabilities`, matching a
        // loaded script's declaration; the badge is seeded per source.
        #expect(store.sources[0].capabilities == ["wy": ["128k", "flac"], "kw": ["128k"]])
        #expect(store.supportsSearch[store.sources[0].id] == true)
        #expect(store.supportsSearch[store.sources[1].id] == false)
        #expect(store.sources[2].capabilities == nil)
        #expect(store.supportsSearch[store.sources[2].id] == nil)

        // Cold start: capabilities persisted, badge map empty; an
        // identical sync still seeds the badges.
        let reopened = CustomSourceStore(fileURL: directory.appendingPathComponent("sources.json"))
        #expect(reopened.supportsSearch.isEmpty)
        reopened.syncManagedSources(items)
        #expect(reopened.sources.map(\.id) == store.sources.map(\.id))
        #expect(reopened.supportsSearch[reopened.sources[0].id] == true)
        #expect(reopened.supportsSearch[reopened.sources[1].id] == false)

        // A script change re-seeds from the new declaration.
        reopened.syncManagedSources([
            .init(managedID: 1, name: "Searchable", version: "2", script: "lx musicUrl a2", sourceURL: nil,
                  capabilities: ["wy": .init(actions: ["musicUrl"], qualitys: ["128k"])]),
        ])
        #expect(reopened.sources.count == 1)
        #expect(reopened.sources[0].capabilities == ["wy": ["128k"]])
        #expect(reopened.supportsSearch[reopened.sources[0].id] == false)
    }

    @Test @MainActor func loadedScriptCorrectsServerCapabilitySeed() async throws {
        let (store, directory) = try makeStore()
        defer { try? FileManager.default.removeItem(at: directory) }
        // The server seed claims search; the fixture script declares
        // `musicUrl` only, so loading must correct badge and tiers.
        store.syncManagedSources([
            .init(managedID: 1, name: "Fixture Source", version: "1", script: Self.script, sourceURL: nil,
                  capabilities: ["wy": .init(actions: ["musicUrl", "musicSearch"], qualitys: ["128k"])]),
        ])
        let id = store.sources[0].id
        #expect(store.supportsSearch[id] == true)
        await store.loadEnabled()
        #expect(store.supportsSearch[id] == false)
        #expect(store.sources[0].capabilities == ["wy": ["128k", "320k", "flac"], "kw": ["128k"]])
    }

    @Test func decodesServerAudioSourceCapabilities() throws {
        let json = #"""
        [
          {"id":1,"name":"A","version":"1","script":"lx","enabled":true,
           "source_url":"","updated_at":"2026-12-18",
           "capabilities":{"wy":{"actions":["musicUrl","search"],"qualitys":["128k","flac"]}}},
          {"id":2,"name":"B","version":"1","script":"lx","enabled":true,
           "source_url":"","updated_at":"2026-12-18","capabilities":null},
          {"id":3,"name":"C","version":"1","script":"lx","enabled":true,
           "source_url":"","updated_at":"2026-12-18"},
          {"id":4,"name":"D","version":"1","script":"lx","enabled":true,
           "source_url":"","updated_at":"2026-12-18",
           "capabilities":{"kg":{}}}
        ]
        """#
        let items = try JSONDecoder().decode([ImunAudioSource].self, from: Data(json.utf8))
        #expect(items[0].capabilities?["wy"]?.actions == ["musicUrl", "search"])
        #expect(items[0].capabilities?["wy"]?.qualitys == ["128k", "flac"])
        #expect(items[1].capabilities == nil)
        #expect(items[2].capabilities == nil)
        #expect(items[3].capabilities?["kg"]?.actions == [])
        #expect(items[3].capabilities?["kg"]?.qualitys == [])
    }
}
