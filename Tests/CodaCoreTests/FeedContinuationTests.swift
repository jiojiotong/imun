import Foundation
import Testing
@testable import CodaCore

/// Endless-feed tail policy regressions: a radio detail batch
/// played as a finite queue hit "已经是最后一首了" after a
/// handful of swipes with no refill request sent (2026-12-22,
/// 8-song queue). Unfiltered radio playback must join the mode
/// continuation and refill before the tail.
@Suite("Feed continuation", .timeLimit(.minutes(1)))
struct FeedContinuationTests {
    @Test func onlyUnfilteredRadioIsEndless() {
        #expect(FeedContinuationPlan.isEndlessRadio(
            kind: "radio", filterIsEmpty: true))
        // A filtered subset stays finite: refilling it with
        // unfiltered radio songs would break the filter.
        #expect(!FeedContinuationPlan.isEndlessRadio(
            kind: "radio", filterIsEmpty: false))
        #expect(!FeedContinuationPlan.isEndlessRadio(
            kind: "playlist", filterIsEmpty: true))
        #expect(!FeedContinuationPlan.isEndlessRadio(
            kind: "song", filterIsEmpty: true))
    }

    @Test func radioRingIDIsNamespacedAwayFromModeIDs() {
        let ringID = FeedContinuationPlan.radioRingID(
            itemKey: "qishui/radio/123")
        #expect(ringID == "radio:qishui/radio/123")
        #expect(ringID != "123")
        #expect(ringID != "familiar")
    }

    @Test func eightSongRadioQueueRefillsBeforeTheTail() {
        // The 2026-12-22 queue: 8 songs, swiping from the head.
        // No refill while plenty remain, refill from the 5th
        // song (3 remaining) on, so the next batch lands
        // before the listener reaches the last song.
        for index in 0..<8 {
            let remaining = FeedContinuationPlan.remaining(
                activeCount: 8, currentIndex: index, playNextCount: 0)
            #expect(remaining == 7 - index)
            #expect(FeedContinuationPlan.shouldRefill(
                remaining: remaining) == (index >= 4))
        }
    }

    @Test func endlessFeedTailDoesNotWrapUnderRepeatAll() {
        // Repeat-all left on from a playlist used to wrap a
        // mode/radio queue back to its head at the tail while
        // the refill was in flight, replaying the batch and
        // stranding the appended songs behind a whole lap. The
        // drained end-of-queue path arms the append resume.
        let tail = PlaybackAdvancePlan.next(
            queueCount: 8, currentIndex: 7, hasPlayNext: false,
            isFM: false, offlineHasCandidates: false,
            repeatMode: .all, qishuiFeed: nil,
            isLoadingQishuiFeed: false, appendExpected: true)
        #expect(tail == .endOfQueue)
        // Mid-queue advance is untouched, and without a feed
        // repeat-all still wraps.
        #expect(PlaybackAdvancePlan.next(
            queueCount: 8, currentIndex: 3, hasPlayNext: false,
            isFM: false, offlineHasCandidates: false,
            repeatMode: .all, qishuiFeed: nil,
            isLoadingQishuiFeed: false, appendExpected: true)
            == .queue(index: 4))
        #expect(PlaybackAdvancePlan.next(
            queueCount: 8, currentIndex: 7, hasPlayNext: false,
            isFM: false, offlineHasCandidates: false,
            repeatMode: .all, qishuiFeed: nil,
            isLoadingQishuiFeed: false)
            == .queue(index: 0))
    }

    @Test func insertsStillQueuedCountAsRemaining() {
        // A play-next interlude leaves currentIndex on the
        // interrupted row; inserts ahead of the tail are real
        // remaining songs and must not trigger an early refill.
        let remaining = FeedContinuationPlan.remaining(
            activeCount: 8, currentIndex: 6, playNextCount: 3)
        #expect(remaining == 4)
        #expect(!FeedContinuationPlan.shouldRefill(remaining: remaining))
        #expect(FeedContinuationPlan.shouldRefill(remaining: 3))
        #expect(FeedContinuationPlan.shouldRefill(remaining: 0))
    }
}
