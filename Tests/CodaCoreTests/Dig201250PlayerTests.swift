import Foundation
import Testing
@testable import CodaCore

/// Dig 201-250 (client playback logic).
@Suite("Dig201-250 player edges")
struct Dig201250PlayerTests {

    private func track(_ id: Int, durationMS: Int = 200_000) -> Track {
        let json: [String: Any] = [
            "id": id, "name": "track \(id)", "ar": [[String: Any]](),
            "al": ["id": 1, "name": "album"], "dt": durationMS,
        ]
        let data = try! JSONSerialization.data(withJSONObject: json)
        return try! JSONDecoder().decode(Track.self, from: data)
    }

    // 201/202: advance arithmetic must not trap or go out of bounds
    @Test func advancePlansSurviveExtremeIndices() {
        #expect(PlaybackAdvancePlan.next(
            queueCount: 3, currentIndex: Int.max, hasPlayNext: false, isFM: false,
            offlineHasCandidates: false, repeatMode: .all,
            qishuiFeed: nil, isLoadingQishuiFeed: false) == .queue(index: 0))
        #expect(PlaybackAdvancePlan.next(
            queueCount: 3, currentIndex: -5, hasPlayNext: false, isFM: false,
            offlineHasCandidates: false, repeatMode: .off,
            qishuiFeed: nil, isLoadingQishuiFeed: false) == .queue(index: 0))
        #expect(PlaybackAdvancePlan.previousIndex(
            queueCount: 3, currentIndex: Int.min, isFM: false, repeatMode: .all) == 2)
        #expect(PlaybackAdvancePlan.previousIndex(
            queueCount: 3, currentIndex: 99, isFM: false, repeatMode: .off) == 2)
        #expect(PlaybackQueuePlan.displayTotal(
            upcomingCount: Int.max, hasCurrent: true,
            upcomingIncludesCurrentCopy: false) == Int.max)
        #expect(PlaybackQueuePlan.next(
            queue: [track(1)], currentIndex: Int.max, inserted: [], fm: [],
            isFM: false, repeatAll: false).isEmpty)
    }

    // 205/207/208: NaN budgets and clocks
    @Test func nanBudgetsAndClocksDoNotFreezePlayback() {
        var limits = PrefetchLimits.playback
        limits.seconds = .nan
        #expect(limits.window([track(1), track(2)]).count == 2)
        #expect(PlaybackStallPlan.shouldFail(bufferingFor: .nan, positionAdvanced: false))
        #expect(PlaybackPausedIntentPlan.action(pausedFor: .nan, nudged: false) == .fail)
        var tracker = PlayedSecondsTracker()
        _ = tracker.sample(position: 0, advancing: true)
        _ = tracker.sample(position: .nan, advancing: true)
        #expect(!tracker.sample(position: 0.5, advancing: true))
        #expect(tracker.playedSeconds == 0.5)
    }

    // 212/213/214: lyric timeline, cascade cap, NaN progress
    @Test func lyricEdges() {
        let lines = [TimedLyricLine(id: "b", time: 30, duration: 2, text: "后"),
                     TimedLyricLine(id: "a", time: 10, duration: 2, text: "前")]
        let position = LyricPlaybackTimeline.position(at: 20, in: lines)
        #expect(position.nextTransitionTime == nil
            || position.nextTransitionTime! > 20)
        #expect(LyricFocusCascadePlanner.lineTimings(
            maximumLineOrder: Int.max, delayPerLine: 0.1,
            delayIncreasePerLine: 0, followingLineBaseDelay: 0,
            catchUpCompletionRatio: 0.5, availableDuration: 1) == nil)
        let timing = TimedLyricTextBuilder.attributes(
            from: [LyricSyllable(text: "字", startTime: 0, endTime: 10)])[0]
        let progress = LyricHighlightRevealProgress.progress(
            playbackTime: .nan, timing: timing,
            detectionMode: .character, durationThreshold: 0.95)
        #expect(progress.isFinite)
    }

    // 216/217: EQ flat-means-off, hidden fallback, AirPods naming
    @MainActor @Test func equalizerEdges() {
        #expect(!AirPods4Route.isAirPods4(outputs: [
            .init(name: "AirPods 4.5", isBluetooth: true)]))
        #expect(AirPods4Route.isAirPods4(outputs: [
            .init(name: "AirPods 4", isBluetooth: true)]))
        #expect(!EqualizerSettings.normalizedPresetName("a\u{202E}b").contains("\u{202E}"))

        let suite = "dig201250.eq.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        defaults.removePersistentDomain(forName: suite)
        defer { defaults.removePersistentDomain(forName: suite) }
        // Hidden preset's curve persisted + selected: launch must
        // fall back to flat sound, not just flat's name.
        defaults.set(true, forKey: "equalizer.enabled")
        defaults.set([5, 5, 5, 0, 0, 0, 0, 0, 0, 0], forKey: "equalizer.gains")
        defaults.set("rock", forKey: "equalizer.preset")
        defaults.set(["rock"], forKey: "equalizer.hiddenBuiltInPresets")
        let settings = EqualizerSettings(defaults: defaults)
        #expect(!settings.configuration.enabled)
        #expect(settings.configuration.gains.allSatisfy { $0 == 0 })
        // Selecting a flat custom curve must not switch EQ on.
        settings.select(EqualizerPreset(
            id: "custom.flat", name: "平", gains: Array(repeating: 0, count: 10),
            preamp: 0))
        #expect(!settings.configuration.enabled)
    }

    // 236/237/239: scoring NaN, sample endpoints, config overrides
    @Test func scoringEdges() {
        var score = QueueOrderScore()
        score.tierScore = 10
        score.total = 10
        score.applyFuture(0.5, weight: .nan)
        #expect(score.total == 10)
        var config = QueueOrderConfig.standard
        config.futurePoolCap = 3
        #expect(QueueOrderScorer.futureSample(Array(0..<10), config: config) == [0, 4, 9])
        let overridden = QueueOrderConfig.standard(
            overriding: ["maxDownloadsPerPick": .nan, "futureWeight": .infinity])
        #expect(overridden.maxDownloadsPerPick >= 1)
        #expect(overridden.futureWeight.isFinite)
    }

    // 240/241: selector escalation saturation, duplicate aging
    @MainActor @Test func selectorEdges() {
        let selector = QueueOrderSelector()
        selector.config.escalationFirstRound = Int.max
        selector.config.escalationFactor = Int.max
        let remaining = [track(1), track(2), track(3)]
        #expect(selector.escalateForTesting(remaining: remaining))
        selector.noteRound(chosen: track(9), pool: [track(1), track(1), track(2)])
        #expect(selector.lostRoundsForTesting(1) == 1)
        #expect(selector.lostRoundsForTesting(2) == 1)
    }

    // 242: junk lines must not consume the sanitized cap
    @Test func lyricSanitizeCapAfterFiltering() {
        let junk = String(repeating: "[1000,1000](1000,1000,0) \n", count: 10_001)
        let valid = "[2000,1000](2000,1000,0)好\n"
        let lines = TimedLyricParser.parseYRC(junk + valid)
        #expect(lines.contains { $0.text == "好" })
    }

    // 245: CDN freshness with NaN clock
    @Test func cdnNanClock() {
        NeteaseCDNHost.reset()
        defer { NeteaseCDNHost.reset() }
        let url = URL(string: "https://m801.music.126.net/a.mp3")!
        let error = NSError(domain: NSURLErrorDomain,
                            code: NSURLErrorCannotFindHost)
        _ = NeteaseCDNHost.failover(from: url, after: error, now: .nan)
        #expect(NeteaseCDNHost.preferred(for: url, now: 100) == url)
        #expect(NeteaseCDNHost.alternate(
            for: URL(string: "https://m801c.music.126.net/a.mp3")!)?.host
            == "m801.music.126.net")
    }

    #if os(macOS)
    // 246/247: damper pending, routed-away vs default
    @Test func outputEdges() {
        var damper = OutputRouteChangeDamper()
        let t0 = Date(timeIntervalSince1970: 1_000)
        _ = damper.hardwareChanged(to: 7, at: t0)
        damper.noteApplied(7)
        #expect(damper.settled(at: t0.addingTimeInterval(10)) == .ignore)
        let device = AudioOutputDevice(
            id: 7, uid: "u7", name: "Speakers", transport: 0)
        #expect(!AudioOutputDevices.isRoutedAway(
            selection: .device(uid: "u7"), devices: [device], defaultID: 7))
        #expect(AudioOutputDevices.isRoutedAway(
            selection: .device(uid: "u7"), devices: [device], defaultID: 9))
    }

    // 249/250: seam resample/calibration NaN
    @Test func seamEdges() {
        #expect(SeamAlignment.resampled([0, 1, 0, -1], from: 1, to: 1e12).isEmpty)
        #expect(SeamAlignment.match(
            probe: Array(repeating: Float(0.5), count: 16),
            reference: Array(repeating: Float(0.5), count: 64),
            expectedIndex: Int.min, radiusSamples: Int.max,
            sampleRate: 44_100) != nil)
        var calibration = SeamLatencyCalibration()
        calibration.foldHead(impliedMilliseconds: .nan)
        #expect(calibration.headMilliseconds.isFinite)
        calibration.foldTail(impliedMilliseconds: .infinity)
        #expect(calibration.tailMilliseconds.isFinite)
        #expect(SeamRelease.lead(rawLead: .nan, deckRate: .nan,
                                 compensation: .infinity) == 0)
    }
    #endif
}
