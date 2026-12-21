import Foundation
import Testing
@testable import CodaCore

private func advanceTrack(_ id: Int) throws -> Track {
    try JSONDecoder().decode(Track.self, from: JSONSerialization.data(withJSONObject: ["id": id, "name": "Track \(id)", "dt": 3000]))
}

private func feed(hasMore: Bool) -> QishuiFeedState {
    QishuiFeedState(kind: .scene(QishuiListeningScene(title: "Scene", mode: "scene", sceneID: nil)),
                    startedAt: 0, hasMore: hasMore)
}

private func nextStep(count: Int = 3, at index: Int = 0, playNext: Bool = false, fm: Bool = false,
                      offline: Bool = false, repeatMode: RepeatMode = .off,
                      qishui: QishuiFeedState? = nil, loading: Bool = false) -> PlaybackAdvancePlan.Next {
    PlaybackAdvancePlan.next(queueCount: count, currentIndex: index, hasPlayNext: playNext, isFM: fm,
                             offlineHasCandidates: offline, repeatMode: repeatMode,
                             qishuiFeed: qishui, isLoadingQishuiFeed: loading)
}

@Suite("Next and previous track decisions")
struct PlaybackAdvancePlanTests {
    @Test func sourcesAreCheckedInPriorityOrder() {
        #expect(nextStep(playNext: true, fm: true, offline: true) == .offline)
        #expect(nextStep(playNext: true, fm: true) == .personalFM)
        #expect(nextStep(playNext: true) == .playNext)
        #expect(nextStep(at: 0) == .queue(index: 1))
        #expect(nextStep(count: 0) == .idle)
    }

    @Test func queueEndWrapsOnlyWithRepeatAll() {
        #expect(nextStep(at: 2) == .endOfQueue)
        #expect(nextStep(at: 2, repeatMode: .one) == .endOfQueue)
        #expect(nextStep(at: 2, repeatMode: .all) == .queue(index: 0))
    }

    @Test func qishuiStreamLoadsMoreInsteadOfWrapping() {
        let more = feed(hasMore: true)
        #expect(nextStep(at: 2, repeatMode: .all, qishui: more) == .loadMoreQishui(more))
        #expect(nextStep(at: 2, qishui: more, loading: true) == .waitForQishui)
        #expect(nextStep(at: 2, repeatMode: .all, qishui: feed(hasMore: false)) == .loadMoreQishui(feed(hasMore: false)))
        #expect(nextStep(at: 0, qishui: more) == .queue(index: 1))
    }

    @Test func previousAlwaysChangesTrackAndWrapsOnlyWhenUseful() {
        #expect(PlaybackAdvancePlan.previousIndex(queueCount: 3, currentIndex: 2, isFM: false, repeatMode: .off) == 1)
        #expect(PlaybackAdvancePlan.previousIndex(queueCount: 3, currentIndex: 0, isFM: false, repeatMode: .off) == nil)
        #expect(PlaybackAdvancePlan.previousIndex(queueCount: 3, currentIndex: 0, isFM: false, repeatMode: .all) == 2)
        #expect(PlaybackAdvancePlan.previousIndex(queueCount: 1, currentIndex: 0, isFM: false, repeatMode: .all) == nil)
        #expect(PlaybackAdvancePlan.previousIndex(queueCount: 3, currentIndex: 2, isFM: true, repeatMode: .all) == nil)
        #expect(PlaybackAdvancePlan.previousIndex(queueCount: 0, currentIndex: 0, isFM: false, repeatMode: .all) == nil)
    }

    @Test func qishuiExclusionsKeepTheRecentWindow() throws {
        let queue = try (0..<250).map { try advanceTrack($0) }
        let excluded = try PlaybackAdvancePlan.qishuiExclusions(
            queue: queue, playNext: [advanceTrack(900)], current: advanceTrack(901))
        #expect(excluded.count == 202)
        #expect(excluded.first?.id == 50)
        #expect(excluded.suffix(2).map(\.id) == [900, 901])
    }

    @Test func failureSkipsUntilStreakBoundThenStops() {
        // Resolve 404, engine load failure and timeout all land in
        // the same decision: skip while the streak is short, stop
        // (retryable) at the bound instead of skipping forever or
        // pausing silently at 0:00.
        for streak in 1..<PlaybackFailurePlan.maxConsecutiveFailures {
            #expect(PlaybackFailurePlan.action(consecutiveFailures: streak, wantsPlayback: true) == .skipToNext)
        }
        #expect(PlaybackFailurePlan.action(
            consecutiveFailures: PlaybackFailurePlan.maxConsecutiveFailures,
            wantsPlayback: true) == .stopAfterStreak)
        #expect(PlaybackFailurePlan.action(
            consecutiveFailures: PlaybackFailurePlan.maxConsecutiveFailures + 3,
            wantsPlayback: true) == .stopAfterStreak)
    }

    @Test func failureWithoutPlaybackIntentStopsRetryable() {
        // Paused / interruption without resume: never advance over
        // the listener, whatever the streak, but still stop in a
        // named retryable state rather than silence.
        #expect(PlaybackFailurePlan.action(consecutiveFailures: 1, wantsPlayback: false) == .stopRetryable)
        #expect(PlaybackFailurePlan.action(
            consecutiveFailures: PlaybackFailurePlan.maxConsecutiveFailures,
            wantsPlayback: false) == .stopRetryable)
    }

    @Test func failurePlanVariantsStayBounded() {
        // Repeat-one / repeat-all over one dead song and a last
        // song with nowhere to skip: the plan itself never loops.
        // Skipping is bounded by the streak, and every terminal
        // state is a named stop, whatever the queue shape -- the
        // player maps skip-at-the-tail to its no-next toast.
        var streak = 0
        var actions: [PlaybackFailurePlan.Action] = []
        for _ in 0..<20 {
            streak += 1
            let action = PlaybackFailurePlan.action(
                consecutiveFailures: streak, wantsPlayback: true)
            actions.append(action)
            if action != .skipToNext { break }
        }
        #expect(actions.count == PlaybackFailurePlan.maxConsecutiveFailures)
        #expect(actions.last == .stopAfterStreak)
        // A success (streak reset by actually playing) re-arms
        // skipping; a pause (intent off) stops retryable at once.
        #expect(PlaybackFailurePlan.action(consecutiveFailures: 1, wantsPlayback: true) == .skipToNext)
        #expect(PlaybackFailurePlan.action(consecutiveFailures: 1, wantsPlayback: false) == .stopRetryable)
    }

    @Test func stallPlanFailsOnlyNoProgressBuffering() {
        // Weak network still delivering, or a short buffering
        // episode that recovers: never a failure. One full
        // no-progress window: fail through the ordinary paths.
        #expect(!PlaybackStallPlan.shouldFail(
            bufferingFor: PlaybackStallPlan.timeout - 1, positionAdvanced: false))
        #expect(!PlaybackStallPlan.shouldFail(
            bufferingFor: PlaybackStallPlan.timeout + 60, positionAdvanced: true))
        #expect(PlaybackStallPlan.shouldFail(
            bufferingFor: PlaybackStallPlan.timeout, positionAdvanced: false))
        // Above the deck's 15s load timeout, so an initial load
        // still settles or fails there first.
        #expect(PlaybackStallPlan.timeout > 15)
    }

    @Test func pausedIntentPlanNudgesOnceThenFails() {
        // Loaded but paused while intent is on (rapid-swipe
        // install window): brief settle is left alone, one nudge,
        // then the ordinary failure paths -- never an indefinite
        // freeze at 0:00 that neither watchdog could see.
        #expect(PlaybackPausedIntentPlan.action(pausedFor: 0, nudged: false) == .wait)
        #expect(PlaybackPausedIntentPlan.action(
            pausedFor: PlaybackPausedIntentPlan.nudgeAfter - 0.1, nudged: false) == .wait)
        #expect(PlaybackPausedIntentPlan.action(
            pausedFor: PlaybackPausedIntentPlan.nudgeAfter, nudged: false) == .nudge)
        #expect(PlaybackPausedIntentPlan.action(
            pausedFor: PlaybackPausedIntentPlan.nudgeAfter + 1, nudged: true) == .wait)
        #expect(PlaybackPausedIntentPlan.action(
            pausedFor: PlaybackPausedIntentPlan.failAfter, nudged: true) == .fail)
        #expect(PlaybackPausedIntentPlan.action(
            pausedFor: PlaybackPausedIntentPlan.failAfter + 60, nudged: false) == .fail)
    }

    @Test func frozenClockPlanNudgesOnceThenFails() {
        // Deck claims .playing but the clock never moves: neither
        // the buffering (.loading) nor paused-intent (.paused)
        // watchdog could see it. Movement always waits; one nudge,
        // then fail -- never an indefinite freeze at 0:00.
        #expect(PlaybackFrozenClockPlan.action(
            frozenFor: 0, nudged: false, positionMoved: false) == .wait)
        #expect(PlaybackFrozenClockPlan.action(
            frozenFor: PlaybackFrozenClockPlan.nudgeAfter - 0.1,
            nudged: false, positionMoved: false) == .wait)
        #expect(PlaybackFrozenClockPlan.action(
            frozenFor: PlaybackFrozenClockPlan.nudgeAfter,
            nudged: false, positionMoved: false) == .nudge)
        #expect(PlaybackFrozenClockPlan.action(
            frozenFor: PlaybackFrozenClockPlan.nudgeAfter + 1,
            nudged: true, positionMoved: false) == .wait)
        #expect(PlaybackFrozenClockPlan.action(
            frozenFor: PlaybackFrozenClockPlan.failAfter,
            nudged: true, positionMoved: false) == .fail)
        #expect(PlaybackFrozenClockPlan.action(
            frozenFor: PlaybackFrozenClockPlan.failAfter + 60,
            nudged: false, positionMoved: true) == .wait)
        #expect(PlaybackFrozenClockPlan.action(
            frozenFor: .nan, nudged: false, positionMoved: false) == .fail)
    }

    @Test func playedSecondsCountsSoundNotPosition() {
        // Resumed/seeked deep into a song and dying a second
        // later must not end a failure streak: only actually
        // sounded seconds count.
        var tracker = PlayedSecondsTracker()
        #expect(!tracker.sample(position: 299, advancing: true))
        #expect(!tracker.sample(position: 300, advancing: true))
        #expect(tracker.playedSeconds == 1)
        // Buffering/paused samples and seek jumps do not count.
        #expect(!tracker.sample(position: 300, advancing: false))
        #expect(!tracker.sample(position: 10, advancing: true))
        #expect(tracker.playedSeconds == 1)
        // Four more sounded seconds reach the reset bound.
        var reached = false
        for step in 1...8 {
            reached = tracker.sample(position: 10 + Double(step) * 0.5, advancing: true)
        }
        #expect(reached)
        #expect(tracker.playedSeconds == 5)
        tracker.reset()
        #expect(tracker.playedSeconds == 0)
        #expect(!tracker.sample(position: 100, advancing: true))
    }

    @Test func reshuffledCycleKeepsEverySongAndAvoidsTheFinishedHead() throws {
        let queue = try (0..<8).map { try advanceTrack($0) }
        for _ in 0..<200 {
            let cycle = PlaybackQueuePlan.reshuffledCycle(queue, avoidingFirstID: 7)
            #expect(cycle.map(\.id).sorted() == Array(0..<8))
            #expect(cycle.first?.id != 7)
        }
        // A single song (or only copies of it) still cycles to itself.
        let one = try [advanceTrack(7)]
        #expect(PlaybackQueuePlan.reshuffledCycle(one, avoidingFirstID: 7).map(\.id) == [7])
        let copies = try [advanceTrack(7), advanceTrack(7)]
        #expect(PlaybackQueuePlan.reshuffledCycle(copies, avoidingFirstID: 7).map(\.id) == [7, 7])
        #expect(PlaybackQueuePlan.reshuffledCycle([], avoidingFirstID: 7).isEmpty)
    }

    @Test func reshuffledCycleKeepingFirstHeadsWithThePickedSong() throws {
        let queue = try (0..<6).map { try advanceTrack($0) }
        for _ in 0..<50 {
            let cycle = PlaybackQueuePlan.reshuffledCycle(keepingFirstAt: 2, in: queue)
            #expect(cycle.first?.id == 2)
            #expect(cycle.map(\.id).sorted() == Array(0..<6))
        }
        #expect(PlaybackQueuePlan.reshuffledCycle(keepingFirstAt: 99, in: queue).map(\.id)
            == Array(0..<6))
    }

    @MainActor @Test func fmRefillRetriesThenReportsFailure() async throws {
        var calls = 0
        let failed = await PersonalFMRefill.load(fetch: { calls += 1; return [] },
                                                 retryDelay: .zero, isCurrent: { true })
        #expect(failed == .failed)
        #expect(calls == 3)

        calls = 0
        let track = try advanceTrack(7)
        let loaded = await PersonalFMRefill.load(fetch: {
            calls += 1
            if calls < 2 { throw URLError(.timedOut) }
            return [track]
        }, retryDelay: .zero, isCurrent: { true })
        #expect(loaded == .loaded([track]))
        #expect(calls == 2)

        let superseded = await PersonalFMRefill.load(fetch: { [track] }, retryDelay: .zero, isCurrent: { false })
        #expect(superseded == .superseded)
    }
}
