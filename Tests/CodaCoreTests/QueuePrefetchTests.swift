import Foundation
import Testing
@testable import CodaCore

private func queueTrack(_ id: Int, seconds: Double = 3) throws -> Track {
    try JSONDecoder().decode(Track.self, from: JSONSerialization.data(withJSONObject: ["id": id, "name": "Track \(id)", "dt": seconds * 1000]))
}

@MainActor
private func waitForPrefetch(_ predicate: () async throws -> Bool) async throws {
    for _ in 0..<600 {
        if try await predicate() { return }
        try await Task.sleep(for: .milliseconds(5))
    }
    struct Timeout: Error {}
    Issue.record("Prefetch did not reach the expected state")
    throw Timeout()
}

@Suite("Queue order and offline selection", .timeLimit(.minutes(1)))
struct PlaybackQueuePlanTests {
    @Test func reorderingPreservesCurrentHistoryAndTheUndisplayedTail() throws {
        let queue = try (0..<350).map { try queueTrack($0) }
        let reordered = try #require(PlaybackQueuePlan.reorderingUpcoming(
            queue: queue, currentIndex: 2, inserted: [], from: IndexSet(integer: 0), to: 4
        ))
        #expect(reordered.prefix(7).map(\.id) == [0, 1, 2, 4, 5, 6, 3])
        #expect(Array(reordered.dropFirst(7)) == Array(queue.dropFirst(7)))
        let next = PlaybackQueuePlan.next(queue: reordered, currentIndex: 2, inserted: [],
                                          fm: [], isFM: false, repeatAll: false)
        #expect(next.prefix(4).map(\.track.id) == [4, 5, 6, 3])
    }

    @Test func draggingAcrossPriorityEntriesKeepsEveryOccurrence() throws {
        let queue = try [queueTrack(1), queueTrack(2), queueTrack(2), queueTrack(3)]
        let priority = try [queueTrack(8), queueTrack(9)]
        let reordered = try #require(PlaybackQueuePlan.reorderingUpcoming(
            queue: queue, currentIndex: 0, inserted: priority, from: IndexSet(integer: 3), to: 0
        ))
        #expect(reordered.map(\.id) == [1, 2, 8, 9, 2, 3])
        let next = PlaybackQueuePlan.next(queue: reordered, currentIndex: 0, inserted: [],
                                          fm: [], isFM: false, repeatAll: true)
        #expect(next.map(\.track.id) == [2, 8, 9, 2, 3, 1])
        let movedPriority = PlaybackQueuePlan.reorderingUpcoming(
            queue: queue, currentIndex: 0, inserted: priority, from: IndexSet(integer: 0), to: 5
        )
        #expect(movedPriority?.map(\.id) == [1, 9, 2, 2, 3, 8])
    }

    @Test func draggingWrapRowsUnderRepeatAll() throws {
        let queue = try (1...4).map { try queueTrack($0) }
        // Current is song 3; the panel shows [4, 1, 2, 3] with the
        // wrap rows 1, 2 and the current copy 3.
        let promoted = try #require(PlaybackQueuePlan.reorderingUpcoming(
            queue: queue, currentIndex: 2, inserted: [], from: IndexSet(integer: 1), to: 0,
            repeatAll: true))
        #expect(promoted.map(\.id) == [4, 2, 3, 1])
        #expect(PlaybackQueuePlan.next(queue: promoted, currentIndex: 2, inserted: [],
                                       fm: [], isFM: false, repeatAll: true).map(\.track.id)
                == [1, 4, 2, 3])
        // Dropping the tail row at the very end lands it just
        // before the current copy instead of failing.
        let demoted = try #require(PlaybackQueuePlan.reorderingUpcoming(
            queue: queue, currentIndex: 2, inserted: [], from: IndexSet(integer: 0), to: 4,
            repeatAll: true))
        #expect(PlaybackQueuePlan.next(queue: demoted, currentIndex: 2, inserted: [],
                                       fm: [], isFM: false, repeatAll: true).map(\.track.id)
                == [1, 2, 4, 3])
        // The current copy itself cannot move within one cycle.
        #expect(PlaybackQueuePlan.reorderingUpcoming(
            queue: queue, currentIndex: 2, inserted: [], from: IndexSet(integer: 3), to: 0,
            repeatAll: true) == nil)
        // Priority entries plus wrap rows keep every occurrence.
        let withPriority = try #require(PlaybackQueuePlan.reorderingUpcoming(
            queue: try (1...3).map { try queueTrack($0) }, currentIndex: 1,
            inserted: [try queueTrack(9)], from: IndexSet(integer: 2), to: 0,
            repeatAll: true))
        #expect(withPriority.map(\.id) == [3, 2, 1, 9])
        #expect(PlaybackQueuePlan.next(queue: withPriority, currentIndex: 1, inserted: [],
                                       fm: [], isFM: false, repeatAll: true).map(\.track.id)
                == [1, 9, 3, 2])
    }

    @Test func movingMultipleRowsUpAndRejectingStaleIndices() throws {
        let queue = try (0..<6).map { try queueTrack($0) }
        let result = PlaybackQueuePlan.reorderingUpcoming(queue: queue, currentIndex: 0, inserted: [],
                                                          from: IndexSet([2, 4]), to: 0)
        #expect(result?.map(\.id) == [0, 3, 5, 1, 2, 4])
        #expect(PlaybackQueuePlan.reorderingUpcoming(queue: queue, currentIndex: -1, inserted: [],
                                                     from: IndexSet(integer: 0), to: 1) == nil)
        #expect(PlaybackQueuePlan.reorderingUpcoming(queue: queue, currentIndex: 0, inserted: [],
                                                     from: IndexSet(integer: 5), to: 0) == nil)
    }

    @Test func usesSavedShuffleOrderInsertionsAndOneLoopOnly() throws {
        let queue = try [queueTrack(3), queueTrack(1), queueTrack(2)]
        let inserted = try [queueTrack(8), queueTrack(9)]
        let plan = PlaybackQueuePlan.next(queue: queue, currentIndex: 1, inserted: inserted, fm: [], isFM: false, repeatAll: true)
        #expect(plan.map(\.track.id) == [8, 9, 2, 3, 1])
        #expect(plan.map(\.origin) == [.inserted(0), .inserted(1), .queue(2), .queue(0), .queue(1)])
        #expect(queue.map(\.id) == [3, 1, 2])
        #expect(PlaybackQueuePlan.next(queue: queue, currentIndex: 2, inserted: [], fm: [], isFM: false, repeatAll: false).isEmpty)
        let fm = PlaybackQueuePlan.next(queue: queue, currentIndex: 0, inserted: inserted, fm: try [queueTrack(7)], isFM: true, repeatAll: true)
        #expect(fm.map(\.track.id) == [7])
    }

    @Test(arguments: [0, 1, 5, 200, 20_000])
    func boundedCandidatesKeepTheSameOccurrenceOrder(limit: Int) throws {
        let queue = try (1...10_000).map { try queueTrack($0) }, inserted = try [queueTrack(99), queueTrack(99)]
        let full = PlaybackQueuePlan.next(queue: queue, currentIndex: 9998, inserted: inserted, fm: [], isFM: false, repeatAll: true)
        let bounded = PlaybackQueuePlan.next(queue: queue, currentIndex: 9998, inserted: inserted, fm: [], isFM: false, repeatAll: true, limit: limit)
        #expect(bounded == Array(full.prefix(limit)))
        let fm = PlaybackQueuePlan.next(queue: [], currentIndex: -1, inserted: [], fm: queue, isFM: true, repeatAll: false, limit: limit)
        #expect(fm.map(\.track.id) == Array(queue.prefix(limit)).map(\.id))
    }

    @Test func playbackWindowCoversTheNextFiveTracksOnWiFiAndThreeOnCellular() throws {
        // WiFi提前缓存后5首、蜂窝后3首. The duration/byte budgets
        // must admit that many ordinary songs, not cut the
        // window short before the track cap binds: five
        // 8-minute tracks fit the WiFi window, three fit the
        // cellular one.
        #expect(PrefetchLimits.playback.tracks == 5)
        #expect(PrefetchLimits.playback.window(
            try (1...8).map { try queueTrack($0, seconds: 480) }).map(\.id) == [1, 2, 3, 4, 5])
        #expect(PrefetchLimits.cellular.tracks == 3)
        #expect(PrefetchLimits.cellular.window(
            try (1...8).map { try queueTrack($0, seconds: 480) }).map(\.id) == [1, 2, 3])
        // The staged opening still lands the next song alone
        // first, on either network.
        #expect(PrefetchLimits.nextOnly.window(
            try (1...8).map { try queueTrack($0, seconds: 240) }).map(\.id) == [1])
    }

    @Test func windowOpensEarlyInTheSongNotNinetySecondsFromTheEnd() throws {
        // A 4-minute song: the full fill opens 10s in. At 2s it
        // landed exactly when the playing stream had only its
        // start-up cushion, and the next song's download (then
        // at the default service type) starved it into
        // play-two-seconds-then-stall on device; by 10s the
        // stream's buffer is built and the fill yields to it.
        #expect(PrefetchWindowPlan.openThreshold(duration: 240) == 10)
        #expect(!PrefetchWindowPlan.shouldOpen(position: 9.9, duration: 240))
        #expect(PrefetchWindowPlan.shouldOpen(position: 10, duration: 240))
        #expect(PrefetchWindowPlan.openThreshold(duration: 100) == 10)
        // Short and unknown durations open at once, as before.
        #expect(PrefetchWindowPlan.openThreshold(duration: 90) == 0)
        #expect(PrefetchWindowPlan.openThreshold(duration: 0) == 0)
        #expect(PrefetchWindowPlan.shouldOpen(position: 0, duration: 60))
        // A bogus position never opens the window.
        #expect(!PrefetchWindowPlan.shouldOpen(position: .nan, duration: 240))
        // The staged opening: the next song alone may land from
        // 3s (sounding, background lane, suspends on a stall),
        // never before, and never later than the full window.
        #expect(!PrefetchWindowPlan.shouldOpenNext(position: 2.9, duration: 240))
        #expect(PrefetchWindowPlan.shouldOpenNext(position: 3, duration: 240))
        #expect(PrefetchWindowPlan.shouldOpenNext(position: 0, duration: 60))
        #expect(!PrefetchWindowPlan.shouldOpenNext(position: .nan, duration: 240))
        // A just-appeared playlist head fills its first three
        // songs ahead of the tap, first song included.
        #expect(PrefetchLimits.head.tracks == 3)
        #expect(PrefetchLimits.head.window(
            try (1...8).map { try queueTrack($0, seconds: 240) }).map(\.id) == [1, 2, 3])
    }

    @Test func countAndDurationLimitsStopAtFirstExcess() throws {
        let limits = PrefetchLimits()
        #expect(limits.window(try (1...8).map { try queueTrack($0) }).count == 5)
        #expect(limits.window(try [queueTrack(1, seconds: 600), queueTrack(2, seconds: 601), queueTrack(3)]).map(\.id) == [1])
        // Unknown duration is missing metadata, not excess: it
        // must not empty the window.
        #expect(limits.window(try [queueTrack(1, seconds: 0), queueTrack(2)]).map(\.id) == [1, 2])
        // The very next track is always in, even over budget.
        #expect(limits.window(try [queueTrack(1, seconds: 1201), queueTrack(2)]).map(\.id) == [1])
    }

    @Test func onlyAFreeNetworkOnAChargedDeviceFillsTheCacheAhead() throws {
        let wifi = DownloadNetworkState(connected: true, expensive: false, constrained: false)
        #expect(QueuePrefetcher.permits(network: wifi, lowPower: false))
        #expect(!QueuePrefetcher.permits(network: wifi, lowPower: true))
        #expect(!QueuePrefetcher.permits(network: .init(connected: true, expensive: true, constrained: false), lowPower: false))
        #expect(!QueuePrefetcher.permits(network: .init(connected: true, expensive: false, constrained: true), lowPower: false))
        #expect(!QueuePrefetcher.permits(network: .init(connected: false, expensive: false, constrained: false), lowPower: false))
        #expect(!QueuePrefetcher.permits(network: .unknown, lowPower: false))
        // Metered: its three-song window may land; Low Data
        // Mode and Low Power still land nothing.
        let cellular = DownloadNetworkState(connected: true, expensive: true, constrained: false)
        #expect(QueuePrefetcher.permitsMetered(network: cellular, lowPower: false))
        #expect(!QueuePrefetcher.permitsMetered(network: cellular, lowPower: true))
        #expect(!QueuePrefetcher.permitsMetered(
            network: .init(connected: true, expensive: true, constrained: true), lowPower: false))
        #expect(!QueuePrefetcher.permitsMetered(network: .unknown, lowPower: false))
        #expect(PrefetchLimits.cellular.window(
            try (1...8).map { try queueTrack($0, seconds: 240) }).map(\.id) == [1, 2, 3])
    }

    @Test func offlineScanSkipsMissingAndOtherAccountAssetsButTakesTheCache() async throws {
        let fixture = try OfflineAudioFixture(), store = fixture.store()
        defer { try? FileManager.default.removeItem(at: store.directory) }
        func descriptor(_ id: Int, scope: String = "a") -> OfflineAudioDescriptor {
            .init(identity: .init(accountScope: scope, trackID: id, source: "netease", quality: "exhigh", format: .mp3,
                                 contentMD5: fixture.descriptor.identity.contentMD5), byteCount: fixture.descriptor.byteCount, duration: 3)
        }
        try await store.importFixture(fixture.data, descriptor: descriptor(4, scope: "b"))
        try await store.importFixture(fixture.data, descriptor: descriptor(5))
        let queue = try (1...5).map { try queueTrack($0) }
        let candidates = PlaybackQueuePlan.next(queue: queue, currentIndex: 0, inserted: [], fm: [], isFM: false, repeatAll: false)
        let found = try #require(try await OfflineQueueSelector.firstAvailable(candidates, scope: "a", quality: "exhigh", store: store) { _ in false })
        #expect(found.candidate.track.id == 5 && found.skipped == 3)
        #expect(found.lease != nil)
        #expect(queue.map(\.id) == [1, 2, 3, 4, 5])
        if let lease = found.lease { try await store.release(lease) }
        // The song cache answers for a song no account downloaded.
        let cached = try #require(try await OfflineQueueSelector.firstAvailable(candidates, scope: "c", quality: "exhigh", store: store) { $0 == 3 })
        #expect(cached.candidate.track.id == 3 && cached.lease == nil && cached.skipped == 1)
        #expect(try await OfflineQueueSelector.firstAvailable(candidates, scope: "c", quality: "exhigh", store: store) { _ in false } == nil)
    }
}

@Suite("Bounded queue prefetch", .timeLimit(.minutes(1)))
@MainActor
struct QueuePrefetchTests {
    private final class Log: @unchecked Sendable {
        private let lock = NSLock()
        private var resolvedIDs: [Int] = []
        private var keptIDs: [(Int, String?)] = []
        func resolved(_ id: Int) { lock.lock(); resolvedIDs.append(id); lock.unlock() }
        func kept(_ id: Int, scope: String?) { lock.lock(); keptIDs.append((id, scope)); lock.unlock() }
        var resolved: [Int] { lock.lock(); defer { lock.unlock() }; return resolvedIDs }
        var kept: [(Int, String?)] { lock.lock(); defer { lock.unlock() }; return keptIDs }
    }

    private func makeCache() -> (AudioCache, URL) {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("QueuePrefetchTests-\(UUID().uuidString)", isDirectory: true)
        return (AudioCache(cacheDirectory: directory), directory)
    }

    private func prefetcher(cache: AudioCache, server: AudioFixtureServer, fixture: OfflineAudioFixture, log: Log,
                            limits: PrefetchLimits = .init(), limitMB: Int = 500, downloaded: Set<Int> = [],
                            byteCount: Int64? = nil) -> QueuePrefetcher {
        QueuePrefetcher(cache: cache, limits: limits, cacheLimitMB: { limitMB }, isDownloaded: { downloaded.contains($0) },
                        resolver: { track, _ in
                            log.resolved(track.id)
                            return .init(url: server.url, servedQuality: "exhigh",
                                         byteCount: byteCount ?? Int64(fixture.data.count), fileExtension: "mp3")
                        },
                        completion: { track, scope in log.kept(track.id, scope: scope) })
    }

    private func request(_ ids: [Int], scope: String? = "a", pending: Set<Int> = [],
                         limits: PrefetchLimits? = nil) throws -> QueuePrefetchRequest {
        // Production passes the upcoming tracks only (the current
        // song, id 1 here, is not in the window unless a repeat
        // wrap puts its next occurrence there). The helper takes
        // the queue including the current song for readability and
        // drops it, matching that contract.
        .init(scope: scope, currentTrackID: 1,
              tracks: try ids.filter { $0 != 1 }.map { try queueTrack($0) }, quality: "exhigh",
              pendingDownloadTrackIDs: pending, limits: limits)
    }

    private func windowRequest(current: Int, tracks ids: [Int], limits: PrefetchLimits,
                               allowsExpensiveNetwork: Bool = false) throws -> QueuePrefetchRequest {
        .init(scope: "a", currentTrackID: current, tracks: try ids.map { try queueTrack($0) },
              quality: "exhigh", pendingDownloadTrackIDs: [], limits: limits,
              allowsExpensiveNetwork: allowsExpensiveNetwork)
    }

    @Test func fillsTheCacheWithUpcomingSongsInOrder() async throws {
        let fixture = try OfflineAudioFixture(), (cache, directory) = makeCache(), log = Log()
        let server = try await AudioFixtureServer(fixture: fixture, mode: .sequential)
        defer { server.stop(); try? FileManager.default.removeItem(at: directory) }
        let prefetcher = prefetcher(cache: cache, server: server, fixture: fixture, log: log)

        prefetcher.update(try request([1, 2, 3]))
        try await waitForPrefetch { prefetcher.completedTrackIDs == [2, 3] }

        // The current song is never fetched; each song was resolved once and
        // landed in the cache at the quality the player will ask for.
        #expect(log.resolved.sorted() == [2, 3])
        #expect(log.kept.map(\.0) == [2, 3] && log.kept.allSatisfy { $0.1 == "a" })
        let entry = try #require(try await cache.entry(for: 2, requestedQuality: "exhigh"))
        #expect(entry.metadata.byteCount == Int64(fixture.data.count) && entry.metadata.servedQuality == "exhigh")
        #expect(try Data(contentsOf: entry.fileURL) == fixture.data)
        #expect(try await cache.entry(for: 3, requestedQuality: "exhigh") != nil)
        #expect(try await cache.entry(for: 1, requestedQuality: "exhigh") == nil)
        #expect(try FileManager.default.contentsOfDirectory(atPath: directory.appendingPathComponent("partial").path).isEmpty)

        // The same window again is a no-op.
        prefetcher.update(try request([1, 2, 3]))
        try await Task.sleep(for: .milliseconds(50))
        #expect(log.resolved.sorted() == [2, 3])
    }

    @Test func suspendHoldsTheWindowAndResumeRetriesTheInterruptedSong() async throws {
        // The playing stream buffering holds the fill: the
        // interrupted song must be retried on resume, not
        // skipped as visited for the rest of the window, and
        // settled accounting must not restart the window.
        let fixture = try OfflineAudioFixture(), (cache, directory) = makeCache(), log = Log()
        let server = try await AudioFixtureServer(fixture: fixture, mode: .sequential)
        defer { server.stop(); try? FileManager.default.removeItem(at: directory) }
        let prefetcher = QueuePrefetcher(
            cache: cache, cacheLimitMB: { 500 }, isDownloaded: { _ in false },
            resolver: { track, _ in
                log.resolved(track.id)
                if log.resolved.count == 1 {
                    // Held until the suspend cancels it.
                    try await Task.sleep(for: .seconds(30))
                }
                return .init(url: server.url, servedQuality: "exhigh",
                             byteCount: Int64(fixture.data.count), fileExtension: "mp3")
            },
            completion: { track, scope in log.kept(track.id, scope: scope) })

        prefetcher.update(try request([1, 2]))
        try await waitForPrefetch { log.resolved == [2] }
        prefetcher.suspend()
        try await Task.sleep(for: .milliseconds(50))
        #expect(prefetcher.completedTrackIDs.isEmpty)
        #expect(log.resolved == [2])

        // Sound returns: the same request resumes the window.
        prefetcher.update(try request([1, 2]))
        try await waitForPrefetch { prefetcher.completedTrackIDs == [2] }
        #expect(log.resolved == [2, 2])
        #expect(try await cache.entry(for: 2, requestedQuality: "exhigh") != nil)
    }

    @Test func wideningTheWindowMidFlightDoesNotRestartTheNextSong() async throws {
        // The staged opening: next song alone a few seconds in,
        // full window at 10s. The widening update must not cancel
        // and re-resolve/re-download the song already landing --
        // that discarded its partial transfer exactly when a
        // skip was most likely -- and the added songs fill after
        // it with the accounting intact.
        let fixture = try OfflineAudioFixture(), (cache, directory) = makeCache(), log = Log()
        let server = try await AudioFixtureServer(fixture: fixture, mode: .sequential)
        defer { server.stop(); try? FileManager.default.removeItem(at: directory) }
        let prefetcher = QueuePrefetcher(
            cache: cache, cacheLimitMB: { 500 }, isDownloaded: { _ in false },
            resolver: { track, _ in
                log.resolved(track.id)
                if track.id == 2 {
                    // Still resolving when the window widens.
                    try await Task.sleep(for: .milliseconds(200))
                }
                return .init(url: server.url, servedQuality: "exhigh",
                             byteCount: Int64(fixture.data.count), fileExtension: "mp3")
            },
            completion: { track, scope in log.kept(track.id, scope: scope) })

        prefetcher.update(try request([1, 2], limits: .nextOnly))
        try await waitForPrefetch { log.resolved == [2] }
        prefetcher.update(try request([1, 2, 3, 4], limits: .playback))
        try await waitForPrefetch { prefetcher.completedTrackIDs == [2, 3, 4] }
        // Each song resolved once; the next song first.
        #expect(log.resolved.first == 2 && log.resolved.sorted() == [2, 3, 4])
        #expect(log.kept.map(\.0) == [2, 3, 4])
    }

    @Test func wideningAfterTheNextSongLandedFillsOnlyTheAddedSongs() async throws {
        let fixture = try OfflineAudioFixture(), (cache, directory) = makeCache(), log = Log()
        let server = try await AudioFixtureServer(fixture: fixture, mode: .sequential)
        defer { server.stop(); try? FileManager.default.removeItem(at: directory) }
        let prefetcher = prefetcher(cache: cache, server: server, fixture: fixture, log: log)

        prefetcher.update(try request([1, 2], limits: .nextOnly))
        try await waitForPrefetch { prefetcher.completedTrackIDs == [2] }
        prefetcher.update(try request([1, 2, 3], limits: .playback))
        try await waitForPrefetch { prefetcher.completedTrackIDs == [2, 3] }
        #expect(log.resolved == [2, 3])
    }

    @Test func rollingAdvanceReplenishesOneWithoutRefetchingTheOverlap() async throws {
        // 播一首补一首: song 2 starts playing, the window shifts
        // from [2,3,4] to [3,4,5]. The overlap is already on the
        // phone and must not be resolved or downloaded again;
        // only the replenished tail song fills.
        let fixture = try OfflineAudioFixture(), (cache, directory) = makeCache(), log = Log()
        let server = try await AudioFixtureServer(fixture: fixture, mode: .sequential)
        defer { server.stop(); try? FileManager.default.removeItem(at: directory) }
        let prefetcher = prefetcher(cache: cache, server: server, fixture: fixture, log: log)

        prefetcher.update(try windowRequest(current: 1, tracks: [2, 3, 4], limits: .cellular,
                                            allowsExpensiveNetwork: true))
        try await waitForPrefetch { prefetcher.completedTrackIDs == [2, 3, 4] }
        prefetcher.update(try windowRequest(current: 2, tracks: [3, 4, 5], limits: .cellular,
                                            allowsExpensiveNetwork: true))
        try await waitForPrefetch { prefetcher.completedTrackIDs == [3, 4, 5] }
        #expect(log.resolved.sorted() == [2, 3, 4, 5])
        #expect(try await cache.entry(for: 5, requestedQuality: "exhigh") != nil)
    }

    @Test func rollingAdvanceMidFlightKeepsTheInFlightSongAndDropsThePlayedOne() async throws {
        // The advance lands while song 3 is still resolving:
        // song 2 (now playing) leaves the window, song 3's
        // transfer is kept, and the tail replenishes after it.
        let fixture = try OfflineAudioFixture(), (cache, directory) = makeCache(), log = Log()
        let server = try await AudioFixtureServer(fixture: fixture, mode: .sequential)
        defer { server.stop(); try? FileManager.default.removeItem(at: directory) }
        let prefetcher = QueuePrefetcher(
            cache: cache, cacheLimitMB: { 500 }, isDownloaded: { _ in false },
            resolver: { track, _ in
                log.resolved(track.id)
                if track.id == 3 { try await Task.sleep(for: .milliseconds(200)) }
                return .init(url: server.url, servedQuality: "exhigh",
                             byteCount: Int64(fixture.data.count), fileExtension: "mp3")
            },
            completion: { track, scope in log.kept(track.id, scope: scope) })

        prefetcher.update(try windowRequest(current: 1, tracks: [2, 3, 4], limits: .cellular,
                                            allowsExpensiveNetwork: true))
        try await waitForPrefetch { prefetcher.completedTrackIDs == [2] }
        // Let the fill loop pick song 3 up (it is still resolving).
        try await Task.sleep(for: .milliseconds(50))
        prefetcher.update(try windowRequest(current: 2, tracks: [3, 4, 5], limits: .cellular,
                                            allowsExpensiveNetwork: true))
        try await waitForPrefetch { prefetcher.completedTrackIDs == [3, 4, 5] }
        // Song 3 resolved once despite the rollover mid-flight.
        #expect(log.resolved.filter { $0 == 3 }.count == 1)
        #expect(log.resolved.sorted() == [2, 3, 4, 5])
    }

    @Test func cellularToWiFiWidensWithoutRestartingAndWiFiToCellularStopsBeyondTheWindow() async throws {
        // Network change mid-window: cellular three widening to
        // WiFi five keeps the in-flight song; narrowing back
        // must not download songs beyond the cellular window.
        let fixture = try OfflineAudioFixture(), (cache, directory) = makeCache(), log = Log()
        let server = try await AudioFixtureServer(fixture: fixture, mode: .sequential)
        defer { server.stop(); try? FileManager.default.removeItem(at: directory) }
        let prefetcher = QueuePrefetcher(
            cache: cache, cacheLimitMB: { 500 }, isDownloaded: { _ in false },
            resolver: { track, _ in
                log.resolved(track.id)
                if track.id == 2 { try await Task.sleep(for: .milliseconds(200)) }
                return .init(url: server.url, servedQuality: "exhigh",
                             byteCount: Int64(fixture.data.count), fileExtension: "mp3")
            },
            completion: { track, scope in log.kept(track.id, scope: scope) })

        prefetcher.update(try windowRequest(current: 1, tracks: [2, 3, 4], limits: .cellular,
                                            allowsExpensiveNetwork: true))
        try await waitForPrefetch { log.resolved.contains(2) }
        try await Task.sleep(for: .milliseconds(50))
        // Handover to WiFi while song 2 is in flight.
        prefetcher.update(try windowRequest(current: 1, tracks: [2, 3, 4, 5, 6], limits: .playback))
        try await waitForPrefetch { prefetcher.completedTrackIDs == [2, 3, 4, 5, 6] }
        #expect(log.resolved.filter { $0 == 2 }.count == 1)

        // A fresh window on WiFi, narrowed to cellular before
        // the tail songs fill: only the cellular three land.
        let (cache2, directory2) = makeCache(), log2 = Log()
        defer { try? FileManager.default.removeItem(at: directory2) }
        let prefetcher2 = QueuePrefetcher(
            cache: cache2, cacheLimitMB: { 500 }, isDownloaded: { _ in false },
            resolver: { track, _ in
                log2.resolved(track.id)
                if track.id == 2 { try await Task.sleep(for: .milliseconds(200)) }
                return .init(url: server.url, servedQuality: "exhigh",
                             byteCount: Int64(fixture.data.count), fileExtension: "mp3")
            },
            completion: { track, scope in log2.kept(track.id, scope: scope) })
        prefetcher2.update(try windowRequest(current: 1, tracks: [2, 3, 4, 5, 6], limits: .playback))
        try await waitForPrefetch { log2.resolved.contains(2) }
        prefetcher2.update(try windowRequest(current: 1, tracks: [2, 3, 4], limits: .cellular,
                                             allowsExpensiveNetwork: true))
        try await waitForPrefetch { prefetcher2.completedTrackIDs == [2, 3, 4] }
        try await Task.sleep(for: .milliseconds(100))
        #expect(try await cache2.entry(for: 5, requestedQuality: "exhigh") == nil)
        #expect(try await cache2.entry(for: 6, requestedQuality: "exhigh") == nil)
    }

    @Test func skipsDownloadedCachedAndPendingSongsAndRevisitsAfterCancellation() async throws {
        let fixture = try OfflineAudioFixture(), (cache, directory) = makeCache(), log = Log()
        let server = try await AudioFixtureServer(fixture: fixture, mode: .sequential)
        defer { server.stop(); try? FileManager.default.removeItem(at: directory) }
        let prefetcher = prefetcher(cache: cache, server: server, fixture: fixture, log: log, downloaded: [2])

        prefetcher.update(try request([1, 2, 3, 4], pending: [3]))
        try await waitForPrefetch { prefetcher.completedTrackIDs == [4] }
        #expect(log.resolved == [4])

        // The pending download was cancelled: the idle window picks it up
        // with the same accounting, and the cached song is not fetched again.
        prefetcher.update(try request([1, 2, 3, 4]))
        try await waitForPrefetch { prefetcher.completedTrackIDs == [4, 3] }
        #expect(log.resolved == [4, 3])
        #expect(try await cache.entry(for: 3, requestedQuality: "exhigh") != nil)
    }

    @Test func aSongOverTheWindowBudgetEndsTheWindowWithoutATransfer() async throws {
        let fixture = try OfflineAudioFixture(), (cache, directory) = makeCache(), log = Log()
        let server = try await AudioFixtureServer(fixture: fixture, mode: .sequential)
        defer { server.stop(); try? FileManager.default.removeItem(at: directory) }
        var limits = PrefetchLimits()
        limits.bytes = Int64(fixture.data.count) + 10
        let prefetcher = prefetcher(cache: cache, server: server, fixture: fixture, log: log, limits: limits)

        prefetcher.update(try request([1, 2, 3]))
        try await waitForPrefetch { prefetcher.completedTrackIDs == [2] }
        try await Task.sleep(for: .milliseconds(50))

        #expect(log.resolved.sorted() == [2, 3])
        #expect(try await cache.entry(for: 3, requestedQuality: "exhigh") == nil)
        #expect(try FileManager.default.contentsOfDirectory(atPath: directory.appendingPathComponent("partial").path).isEmpty)
    }

    @Test func aSongTheCacheCannotHoldIsSkipped() async throws {
        let fixture = try OfflineAudioFixture(), (cache, directory) = makeCache(), log = Log()
        let server = try await AudioFixtureServer(fixture: fixture, mode: .sequential)
        defer { server.stop(); try? FileManager.default.removeItem(at: directory) }
        let prefetcher = prefetcher(cache: cache, server: server, fixture: fixture, log: log, limitMB: 1, byteCount: 2_000_000)

        prefetcher.update(try request([1, 2, 3]))
        try await waitForPrefetch { log.resolved.sorted() == [2, 3] }
        try await Task.sleep(for: .milliseconds(50))

        #expect(prefetcher.completedTrackIDs.isEmpty)
        #expect(try await cache.usage() == .zero)
    }

    @Test func replacingTheQueueDropsTheTransferInFlight() async throws {
        let fixture = try OfflineAudioFixture(), (cache, directory) = makeCache(), log = Log()
        let slow = try await AudioFixtureServer(fixture: fixture, mode: .sequential, delay: 0.2)
        defer { slow.stop(); try? FileManager.default.removeItem(at: directory) }
        let prefetcher = prefetcher(cache: cache, server: slow, fixture: fixture, log: log)

        prefetcher.update(try request([1, 2]))
        try await waitForPrefetch { log.resolved == [2] }
        prefetcher.update(nil)
        try await Task.sleep(for: .milliseconds(300))

        #expect(prefetcher.completedTrackIDs.isEmpty)
        #expect(log.kept.isEmpty)
        #expect(try await cache.entry(for: 2, requestedQuality: "exhigh") == nil)
        #expect(((try? FileManager.default.contentsOfDirectory(atPath: directory.appendingPathComponent("partial").path)) ?? []).isEmpty)
    }

    @Test func aTransientNetworkFailureRetriesOnceInsteadOfStoppingTheWindow() async throws {
        let fixture = try OfflineAudioFixture(), (cache, directory) = makeCache(), log = Log()
        let server = try await AudioFixtureServer(fixture: fixture, mode: .sequential)
        defer { server.stop(); try? FileManager.default.removeItem(at: directory) }
        final class FailOnce: @unchecked Sendable {
            private let lock = NSLock()
            private var failed = false
            func shouldFail() -> Bool {
                lock.lock(); defer { lock.unlock() }
                if failed { return false }
                failed = true
                return true
            }
        }
        let failOnce = FailOnce()
        let prefetcher = QueuePrefetcher(
            cache: cache, limits: PrefetchLimits(), cacheLimitMB: { 500 },
            isDownloaded: { _ in false },
            resolver: { track, _ in
                log.resolved(track.id)
                return .init(url: server.url, servedQuality: "exhigh",
                             byteCount: Int64(fixture.data.count), fileExtension: "mp3")
            },
            download: { request, _ in
                if failOnce.shouldFail() { throw URLError(.networkConnectionLost) }
                return try await URLSession.shared.download(for: request)
            },
            completion: { track, scope in log.kept(track.id, scope: scope) },
            retryDelay: .milliseconds(10))

        prefetcher.update(try request([1, 2, 3]))
        // Track 2's retry cools down behind track 3 instead of
        // sleeping at the head of the window: 3 lands first.
        try await waitForPrefetch { prefetcher.completedTrackIDs == [3, 2] }
        #expect(log.resolved.sorted() == [2, 2, 3])
    }

    @Test func unknownByteCountStillCapsTheTransferAtTheWindowBudget() async throws {
        let fixture = try OfflineAudioFixture(), (cache, directory) = makeCache(), log = Log()
        defer { try? FileManager.default.removeItem(at: directory) }
        final class Caps: @unchecked Sendable {
            private let lock = NSLock()
            private var values: [Int64] = []
            func record(_ cap: Int64) { lock.lock(); values.append(cap); lock.unlock() }
            var recorded: [Int64] { lock.lock(); defer { lock.unlock() }; return values }
        }
        let caps = Caps()
        var limits = PrefetchLimits()
        limits.bytes = Int64(fixture.data.count) - 1
        let prefetcher = QueuePrefetcher(
            cache: cache, limits: limits, cacheLimitMB: { 500 },
            isDownloaded: { _ in false },
            resolver: { track, _ in
                log.resolved(track.id)
                // The server did not say the size: this used to pass
                // the budget check and download in full, then discard.
                return .init(url: URL(string: "https://example.invalid/song.mp3")!,
                             servedQuality: "exhigh", byteCount: 0, fileExtension: "mp3")
            },
            download: { _, cap in
                caps.record(cap)
                throw URLError(.dataLengthExceedsMaximum)
            },
            completion: { track, scope in log.kept(track.id, scope: scope) },
            retryDelay: .milliseconds(10))
        prefetcher.update(try request([1, 2]))
        try await waitForPrefetch { caps.recorded.count >= 1 }
        // Over the remaining window budget is deterministic: no
        // delayed retry re-downloading up to the same cap, and the
        // window ends like a known over-budget byteCount.
        try await Task.sleep(for: .milliseconds(100))
        #expect(caps.recorded == [limits.bytes])
        #expect(prefetcher.completedTrackIDs.isEmpty)
        #expect(log.kept.isEmpty)
    }

    @Test func aSongOverTheEntryCeilingIsSkippedNotWindowEnding() async throws {
        let fixture = try OfflineAudioFixture(), (cache, directory) = makeCache(), log = Log()
        defer { try? FileManager.default.removeItem(at: directory) }
        // Default limits leave far more window budget than the
        // per-entry ceiling, so the cap that bound track 2 was the
        // ceiling: track 3 behind it must still fill.
        let prefetcher = QueuePrefetcher(
            cache: cache, limits: PrefetchLimits(), cacheLimitMB: { 500 },
            isDownloaded: { _ in false },
            resolver: { track, _ in
                log.resolved(track.id)
                return .init(url: URL(string: "https://example.invalid/\(track.id).mp3")!,
                             servedQuality: "exhigh", byteCount: 0, fileExtension: "mp3")
            },
            download: { request, _ in
                if request.url?.lastPathComponent == "2.mp3" {
                    throw URLError(.dataLengthExceedsMaximum)
                }
                let temporary = FileManager.default.temporaryDirectory
                    .appendingPathComponent("prefetch-skip-\(UUID().uuidString).mp3")
                try fixture.data.write(to: temporary)
                let response = HTTPURLResponse(
                    url: request.url!, statusCode: 200, httpVersion: nil,
                    headerFields: ["Content-Type": "audio/mpeg",
                                   "Content-Length": "\(fixture.data.count)"])!
                return (temporary, response)
            },
            completion: { track, scope in log.kept(track.id, scope: scope) },
            retryDelay: .milliseconds(10))
        prefetcher.update(try request([2, 3]))
        try await waitForPrefetch { prefetcher.completedTrackIDs == [3] }
        #expect(log.resolved.sorted() == [2, 3])
        #expect(try await cache.entry(for: 3, requestedQuality: "exhigh") != nil)
    }

    @Test func anAlreadyCachedSongDoesNotConsumeTheWindowBudget() async throws {
        let fixture = try OfflineAudioFixture(), (cache, directory) = makeCache(), log = Log()
        let server = try await AudioFixtureServer(fixture: fixture, mode: .sequential)
        defer { server.stop(); try? FileManager.default.removeItem(at: directory) }
        let first = prefetcher(cache: cache, server: server, fixture: fixture, log: log)
        first.update(try request([1, 2]))
        try await waitForPrefetch { first.completedTrackIDs == [2] }

        var limits = PrefetchLimits()
        limits.bytes = Int64(fixture.data.count) + 10
        let second = prefetcher(cache: cache, server: server, fixture: fixture, log: log, limits: limits)
        second.update(try request([1, 2, 3]))
        try await waitForPrefetch { second.completedTrackIDs == [3] }
        #expect(try await cache.entry(for: 3, requestedQuality: "exhigh") != nil)
    }

    @Test func nextSongDownloadsWhileALaterResolveIsStillRunning() async throws {
        // Pipelining: collecting every resolve before downloading
        // held the next song hostage to the slowest resolve in the
        // window. Track 3's resolve is gated shut; track 2 must
        // still land.
        let fixture = try OfflineAudioFixture(), (cache, directory) = makeCache(), log = Log()
        defer { try? FileManager.default.removeItem(at: directory) }
        final class Gate: @unchecked Sendable {
            private let lock = NSLock()
            private var continuation: CheckedContinuation<Void, Never>?
            private var opened = false
            func wait() async {
                await withCheckedContinuation { continuation in
                    self.lock.lock()
                    if self.opened { self.lock.unlock(); continuation.resume(); return }
                    self.continuation = continuation
                    self.lock.unlock()
                }
            }
            func open() {
                lock.lock()
                opened = true
                let continuation = self.continuation
                self.continuation = nil
                lock.unlock()
                continuation?.resume()
            }
        }
        let gate = Gate()
        let prefetcher = QueuePrefetcher(
            cache: cache, limits: PrefetchLimits(), cacheLimitMB: { 500 },
            isDownloaded: { _ in false },
            resolver: { track, _ in
                log.resolved(track.id)
                if track.id == 3 { await gate.wait() }
                return .init(url: URL(string: "https://example.invalid/\(track.id).mp3")!,
                             servedQuality: "exhigh", byteCount: Int64(fixture.data.count),
                             fileExtension: "mp3")
            },
            download: { request, _ in
                let temporary = FileManager.default.temporaryDirectory
                    .appendingPathComponent("prefetch-pipeline-\(UUID().uuidString).mp3")
                try fixture.data.write(to: temporary)
                let response = HTTPURLResponse(
                    url: request.url!, statusCode: 200, httpVersion: nil,
                    headerFields: ["Content-Type": "audio/mpeg",
                                   "Content-Length": "\(fixture.data.count)"])!
                return (temporary, response)
            },
            completion: { track, scope in log.kept(track.id, scope: scope) },
            retryDelay: .milliseconds(10))
        prefetcher.update(try request([1, 2, 3]))
        // Track 2 lands while track 3 is still resolving.
        try await waitForPrefetch { prefetcher.completedTrackIDs == [2] }
        #expect(log.resolved.sorted() == [2, 3])
        #expect(try await cache.entry(for: 2, requestedQuality: "exhigh") != nil)
        #expect(try await cache.entry(for: 3, requestedQuality: "exhigh") == nil)
        gate.open()
        try await waitForPrefetch { prefetcher.completedTrackIDs == [2, 3] }
    }

    @Test func aRealLengthSongDownloadedToAPartFileIsKeptNotDiscarded() async throws {
        // Regression: the transfer lands as `prefetch-<uuid>.part`
        // and the duration probe ran AVURLAsset on that name.
        // AVFoundation picks its parser from the extension, so
        // every real song (>30s, the probe gate) read as
        // unmeasured and the finished download was discarded --
        // the fill spent the bytes and kept nothing. The other
        // tests use 3s tracks, under the gate, so they never saw
        // it. Here the address also carries no extension and a
        // generic content type, so the type must be sniffed.
        let (cache, directory) = makeCache(), log = Log()
        defer { try? FileManager.default.removeItem(at: directory) }
        // 20 seconds of silent 8kHz mono WAV, built byte by byte.
        func le16(_ value: UInt16) -> Data {
            withUnsafeBytes(of: value.littleEndian) { Data($0) }
        }
        func le32(_ value: UInt32) -> Data {
            withUnsafeBytes(of: value.littleEndian) { Data($0) }
        }
        let dataBytes = 8000 * 2 * 20
        var wav = Data()
        wav.append(Data("RIFF".utf8)); wav.append(le32(UInt32(36 + dataBytes)))
        wav.append(Data("WAVEfmt ".utf8)); wav.append(le32(16))
        wav.append(le16(1)); wav.append(le16(1)); wav.append(le32(8000))
        wav.append(le32(16000)); wav.append(le16(2)); wav.append(le16(16))
        wav.append(Data("data".utf8)); wav.append(le32(UInt32(dataBytes)))
        wav.append(Data(count: dataBytes))
        final class Seen: @unchecked Sendable {
            private let lock = NSLock()
            private var expensive = false
            private var background = true
            func record(_ request: URLRequest) {
                lock.lock()
                expensive = request.allowsExpensiveNetworkAccess
                background = request.networkServiceType == .background
                lock.unlock()
            }
            var values: (Bool, Bool) { lock.lock(); defer { lock.unlock() }; return (expensive, background) }
        }
        let seen = Seen()
        let prefetcher = QueuePrefetcher(
            cache: cache, cacheLimitMB: { 500 }, isDownloaded: { _ in false },
            resolver: { track, _ in
                log.resolved(track.id)
                return .init(url: URL(string: "https://example.invalid/stream")!,
                             servedQuality: "exhigh", byteCount: 0, fileExtension: nil)
            },
            download: { request, _ in
                seen.record(request)
                let temporary = FileManager.default.temporaryDirectory
                    .appendingPathComponent("prefetch-\(UUID().uuidString).part")
                try wav.write(to: temporary)
                let response = HTTPURLResponse(
                    url: request.url!, statusCode: 200, httpVersion: nil,
                    headerFields: ["Content-Type": "application/octet-stream",
                                   "Content-Length": "\(wav.count)"])!
                return (temporary, response)
            },
            completion: { track, scope in log.kept(track.id, scope: scope) })
        prefetcher.update(QueuePrefetchRequest(
            scope: "a", currentTrackID: 1,
            tracks: [try queueTrack(2, seconds: 240)], quality: "exhigh",
            pendingDownloadTrackIDs: [], limits: .nextOnly,
            allowsExpensiveNetwork: true))
        try await waitForPrefetch { prefetcher.completedTrackIDs == [2] }
        let entry = try #require(try await cache.entry(for: 2, requestedQuality: "exhigh"))
        #expect(entry.fileURL.pathExtension == "wav")
        #expect(entry.metadata.byteCount == Int64(wav.count))
        // The next song on a metered network: allowed to use it,
        // but still in the background service-type lane so it
        // yields the link to the playing stream.
        #expect(seen.values.0 && seen.values.1)
    }
}

@Suite("Queue header count and duration formatting")
struct QueueDisplayTotalTests {
    @Test func repeatAllWrapCopyIsNotDoubleCounted() {
        // 4-song loop, current included at the end of upcoming.
        #expect(PlaybackQueuePlan.displayTotal(
            upcomingCount: 4, hasCurrent: true, upcomingIncludesCurrentCopy: true) == 4)
        // Plain queue: current plus the three after it.
        #expect(PlaybackQueuePlan.displayTotal(
            upcomingCount: 3, hasCurrent: true, upcomingIncludesCurrentCopy: false) == 4)
        // Inserted current song under repeat-all is not in upcoming.
        #expect(PlaybackQueuePlan.displayTotal(
            upcomingCount: 4, hasCurrent: true, upcomingIncludesCurrentCopy: false) == 5)
        #expect(PlaybackQueuePlan.displayTotal(
            upcomingCount: 0, hasCurrent: false, upcomingIncludesCurrentCopy: false) == 0)
    }

    @Test func bogusDurationsFormatAsZeroInsteadOfTrapping() {
        #expect(Formatters.duration(0) == "0:00")
        #expect(Formatters.duration(-90) == "0:00")
        #expect(Formatters.duration(.nan) == "0:00")
        #expect(Formatters.duration(.infinity) == "0:00")
        #expect(Formatters.duration(1e30) != "0:00")
        #expect(Formatters.duration(65) == "1:05")
        #expect(Formatters.duration(3599.6) == "60:00")
        #expect(Formatters.longDuration(.nan).contains("0"))
        #expect(Formatters.longDuration(-5).contains("0"))
    }
}
