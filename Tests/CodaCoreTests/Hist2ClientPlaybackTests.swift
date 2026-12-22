import Foundation
import Testing
@testable import CodaCore

/// Historical client-playback residuals: lock-screen watchdog
/// timing, swipe-up flicks, lock-screen rate extrapolation, and
/// the paused-seek stall's timeout basis.
@Suite("Hist2 client playback residuals")
struct Hist2ClientPlaybackTests {

    @Test func watchdogCreditBoundsSuspensionGaps() {
        // Foreground sampling keeps real time.
        #expect(abs(PlaybackWatchdogPlan.creditedElapsed(previous: 1, gap: 0.033) - 1.033) < 0.0001)
        #expect(PlaybackWatchdogPlan.creditedElapsed(previous: 1, gap: 0.5) == 1.5)
        // One wake-up sample after a long suspension credits only
        // the bounded slice, never the whole timeout at once:
        // the paused-intent watchdog must nudge before it fails,
        // and a buffering stream must not fail on wake.
        let afterWake = PlaybackWatchdogPlan.creditedElapsed(previous: 0, gap: 3600)
        #expect(afterWake == PlaybackWatchdogPlan.maxSampleCredit)
        #expect(PlaybackPausedIntentPlan.action(pausedFor: afterWake, nudged: false) == .nudge)
        #expect(!PlaybackStallPlan.shouldFail(bufferingFor: afterWake, positionAdvanced: false))
        // Broken clocks credit the same bounded slice.
        #expect(PlaybackWatchdogPlan.creditedElapsed(previous: 0, gap: .nan)
            == PlaybackWatchdogPlan.maxSampleCredit)
        #expect(PlaybackWatchdogPlan.creditedElapsed(previous: .nan, gap: -5) == 0)
    }

    @Test func frozenDeckAccumulatesAcrossLockScreenSamples() {
        // Samples landing 10s apart on the lock screen used to
        // re-anchor the frozen episode every time, so it never
        // reached the fail window. Credited time accumulates.
        var elapsed: TimeInterval = 0
        var action = PlaybackFrozenClockPlan.Action.wait
        for _ in 0..<10 {
            elapsed = PlaybackWatchdogPlan.creditedElapsed(previous: elapsed, gap: 10)
            action = PlaybackFrozenClockPlan.action(
                frozenFor: elapsed, nudged: elapsed > PlaybackFrozenClockPlan.nudgeAfter,
                positionMoved: false)
            if action == .fail { break }
        }
        #expect(action == .fail)
        #expect(elapsed >= PlaybackFrozenClockPlan.failAfter)
    }

    @Test func swipeFlickAndDiagonalClaimAdvance() {
        // Fast flick: little travel, long predicted end.
        #expect(UpNextSwipePlan.shouldAdvance(distance: 30, predictedDistance: 700, pageHeight: 800))
        // Slow drag past the line advances; a short slow drag does not.
        #expect(UpNextSwipePlan.shouldAdvance(distance: 200, predictedDistance: 200, pageHeight: 800))
        #expect(UpNextSwipePlan.shouldAdvance(distance: 60, predictedDistance: 80, pageHeight: 800))
        #expect(!UpNextSwipePlan.shouldAdvance(distance: 30, predictedDistance: 80, pageHeight: 800))
        #expect(!UpNextSwipePlan.shouldAdvance(distance: 10, predictedDistance: 700, pageHeight: 800))
        #expect(!UpNextSwipePlan.shouldAdvance(distance: .nan, predictedDistance: 700, pageHeight: 800))
        // Diagonal swipe-up claims; horizontal scrubber movement does not.
        #expect(UpNextSwipePlan.claims(dx: 90, dy: -100))
        #expect(UpNextSwipePlan.claims(dx: 100, dy: -90))
        #expect(!UpNextSwipePlan.claims(dx: 200, dy: -90))
        #expect(!UpNextSwipePlan.claims(dx: 0, dy: 100))
    }

    @Test func lockScreenRateOnlyWhileSounding() {
        #expect(NowPlayingRatePlan.effective(requested: 1, isPlaying: true, showsPlaybackLoading: false) == 1)
        // Resolving / buffering: no extrapolation over silence.
        #expect(NowPlayingRatePlan.effective(requested: 1, isPlaying: true, showsPlaybackLoading: true) == 0)
        #expect(NowPlayingRatePlan.effective(requested: 1, isPlaying: false, showsPlaybackLoading: false) == 0)
        #expect(NowPlayingRatePlan.effective(requested: .nan, isPlaying: true, showsPlaybackLoading: false) == 0)
        #expect(NowPlayingRatePlan.effective(requested: 99, isPlaying: true, showsPlaybackLoading: false) == 4)
    }
}
