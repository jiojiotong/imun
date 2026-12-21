import Foundation
import Testing
@testable import CodaCore

@Suite("bug-next3 client playback/UI/queue")
struct BugNext3ClientTests {
    private func track(_ id: Int) throws -> Track {
        try JSONDecoder().decode(Track.self, from: JSONSerialization.data(
            withJSONObject: ["id": id, "name": "Track \(id)", "dt": 180_000]))
    }

    @Test func priorityRowsReorderWithoutAQueuePlayhead() throws {
        // Current song arrived via play-next over an empty queue:
        // every upcoming row is a priority entry and dragging one
        // used to snap back because reorderingUpcoming needs a
        // queue row for the playhead.
        let inserted = try [track(8), track(9), track(8)]
        let moved = PlaybackQueuePlan.reorderingInserted(
            inserted, from: IndexSet(integer: 2), to: 0)
        #expect(moved?.map(\.id) == [8, 8, 9])
        let demoted = PlaybackQueuePlan.reorderingInserted(
            inserted, from: IndexSet(integer: 0), to: 3)
        #expect(demoted?.map(\.id) == [9, 8, 8])
        #expect(PlaybackQueuePlan.reorderingInserted(
            inserted, from: IndexSet(integer: 3), to: 0) == nil)
        #expect(PlaybackQueuePlan.reorderingInserted(
            inserted, from: IndexSet(integer: 0), to: 4) == nil)
        #expect(PlaybackQueuePlan.reorderingInserted(
            inserted, from: IndexSet(), to: 0) == nil)
    }

    @Test func interruptedRowDoesNotLightWhileInsertPlays() {
        // Queue [1, 2], playhead index 0, but song 9 (a play-next
        // insert) is sounding: row 1 is the interrupted song, not
        // the current one.
        #expect(!TrackRowCurrentPlan.isCurrent(
            trackID: 1, listIndex: 0, listTrackIDs: [1, 2],
            currentTrackID: 9, currentIndex: 0,
            queueIDs: [1, 2], shuffledQueueIDs: [], listedOrder: true))
        #expect(TrackRowCurrentPlan.isCurrent(
            trackID: 1, listIndex: 0, listTrackIDs: [1, 2],
            currentTrackID: 1, currentIndex: 0,
            queueIDs: [1, 2], shuffledQueueIDs: [], listedOrder: true))
        // Duplicate copies: only the playing occurrence lights.
        #expect(!TrackRowCurrentPlan.isCurrent(
            trackID: 1, listIndex: 0, listTrackIDs: [1, 2, 1],
            currentTrackID: 1, currentIndex: 2,
            queueIDs: [1, 2, 1], shuffledQueueIDs: [], listedOrder: true))
        #expect(TrackRowCurrentPlan.isCurrent(
            trackID: 1, listIndex: 2, listTrackIDs: [1, 2, 1],
            currentTrackID: 1, currentIndex: 2,
            queueIDs: [1, 2, 1], shuffledQueueIDs: [], listedOrder: true))
        // Shuffled duplicates compare occurrence ordinals, and an
        // insert over the shuffled playhead lights nothing here.
        #expect(TrackRowCurrentPlan.isCurrent(
            trackID: 1, listIndex: 2, listTrackIDs: [1, 2, 1],
            currentTrackID: 1, currentIndex: 0,
            queueIDs: [1, 2, 1], shuffledQueueIDs: [1, 1, 2],
            listedOrder: false))
        #expect(!TrackRowCurrentPlan.isCurrent(
            trackID: 1, listIndex: 0, listTrackIDs: [1, 2, 1],
            currentTrackID: 9, currentIndex: 0,
            queueIDs: [1, 2, 1], shuffledQueueIDs: [1, 1, 2],
            listedOrder: false))
        // A list that is not the queue falls back to identity.
        #expect(TrackRowCurrentPlan.isCurrent(
            trackID: 9, listIndex: 0, listTrackIDs: [9, 2],
            currentTrackID: 9, currentIndex: 0,
            queueIDs: [1, 2], shuffledQueueIDs: [], listedOrder: true))
    }

    @Test func rememberedAdvanceJudgesMoreThanTheTrackID() {
        let before = RememberedAdvancePlan.Snapshot(
            generation: 4, currentIndex: 2, currentTrackID: 7,
            pendingCounts: [0, 0, 0])
        // Landed on a duplicate copy of the same song: the id is
        // unchanged, but the generation and playhead moved.
        #expect(RememberedAdvancePlan.advanceWasConsumed(
            before: before,
            after: .init(generation: 5, currentIndex: 3,
                         currentTrackID: 7, pendingCounts: [0, 0, 0])))
        // Remembered by another refill instead of starting.
        #expect(RememberedAdvancePlan.advanceWasConsumed(
            before: before,
            after: .init(generation: 4, currentIndex: 2,
                         currentTrackID: 7, pendingCounts: [1, 0, 0])))
        // Toast-only no-op (end of queue, wrong platform).
        #expect(!RememberedAdvancePlan.advanceWasConsumed(
            before: before, after: before))
    }

    @Test func seededShuffleCycleIsThePreviewedCycle() throws {
        let queue = try (0..<10).map { try track($0) }
        let first = PlaybackQueuePlan.reshuffledCycle(
            queue, avoidingFirstID: 9, seed: 42)
        let again = PlaybackQueuePlan.reshuffledCycle(
            queue, avoidingFirstID: 9, seed: 42)
        #expect(first.map(\.id) == again.map(\.id))
        #expect(first.map(\.id).sorted() == Array(0..<10))
        #expect(first.first?.id != 9)
        // A consumed cycle advances the seed, so laps differ
        // (overwhelmingly; assert the orders are not all equal).
        let laps = (0..<8).map { lap in
            PlaybackQueuePlan.reshuffledCycle(
                queue, avoidingFirstID: 9,
                seed: 42 &+ UInt64(lap) &* 0x9E37_79B9_7F4A_7C15).map(\.id)
        }
        #expect(Set(laps).count > 1)
        for lap in laps { #expect(lap.first != 9) }
        let one = try [track(7)]
        #expect(PlaybackQueuePlan.reshuffledCycle(
            one, avoidingFirstID: 7, seed: 1).map(\.id) == [7])
        #expect(PlaybackQueuePlan.reshuffledCycle(
            [], avoidingFirstID: 7, seed: 1).isEmpty)
    }

    @Test func insertedCurrentSlotFollowsTheInterruptedSong() throws {
        // Listed [1, 2, 3, 4]; shuffle order [4, 2, 1, 3] with the
        // playhead on 2 (shuffled index 1) interrupted by insert 9.
        // The listed slot is after 2 (index 2), not after shuffled
        // index 1 in the listed queue (which would also be 2 here,
        // so use an interrupted song whose orders disagree more):
        // interrupted 4 at shuffled index 0 lists last, slot 4.
        let queue = try [track(1), track(2), track(3), track(4)]
        let shuffled = try [track(4), track(2), track(1), track(3)]
        #expect(PlaybackQueuePlan.insertedCurrentSlot(
            queue: queue, activeQueue: shuffled, currentIndex: 0,
            currentID: 9, historyTrackID: 4, historyQueueIndex: 0,
            historyForTrackID: 9) == 4)
        // Without history, the active row at the playhead names
        // the interrupted song.
        #expect(PlaybackQueuePlan.insertedCurrentSlot(
            queue: queue, activeQueue: shuffled, currentIndex: 0,
            currentID: 9, historyTrackID: nil, historyQueueIndex: nil,
            historyForTrackID: nil) == 4)
        // Duplicate interrupted copies keep their occurrence: the
        // second 1 in shuffled [1, 3, 1] is the second 1 listed.
        let dupQueue = try [track(1), track(2), track(1)]
        let dupShuffled = try [track(1), track(2), track(1)]
        #expect(PlaybackQueuePlan.insertedCurrentSlot(
            queue: dupQueue, activeQueue: dupShuffled, currentIndex: 2,
            currentID: 9, historyTrackID: 1, historyQueueIndex: 2,
            historyForTrackID: 9) == 3)
        // Stale history for another insert falls back to the
        // active row; no interrupted song falls back to the old
        // slot after the playhead index.
        #expect(PlaybackQueuePlan.insertedCurrentSlot(
            queue: queue, activeQueue: queue, currentIndex: 1,
            currentID: 2, historyTrackID: 1, historyQueueIndex: 0,
            historyForTrackID: 8) == 2)
    }
}
