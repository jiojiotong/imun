import Foundation
import Testing
@testable import CodaCore

@Suite("bug-r3 client playback/UI/gesture/queue")
struct BugR3ClientTests {
    private func track(_ id: Int) throws -> Track {
        try JSONDecoder().decode(Track.self, from: JSONSerialization.data(
            withJSONObject: ["id": id, "name": "Track \(id)", "dt": 180_000]))
    }

    @Test func offlinePreviousWalksBackwardsAndWraps() throws {
        // Offline next scanned forwards for a downloaded song;
        // previous started the immediate neighbour and stopped on
        // the missing-track alert, killing the playing song.
        let queue = try [1, 2, 3, 4, 5].map { try track($0) }
        func origins(_ candidates: [PlaybackQueueCandidate]) -> [Int] {
            candidates.map {
                if case .queue(let index) = $0.origin { return index }
                return -1
            }
        }
        #expect(origins(PlaybackQueuePlan.previousCandidates(
            queue: queue, currentIndex: 2, repeatAll: false)) == [1, 0])
        #expect(origins(PlaybackQueuePlan.previousCandidates(
            queue: queue, currentIndex: 2, repeatAll: true)) == [1, 0, 4, 3])
        #expect(origins(PlaybackQueuePlan.previousCandidates(
            queue: queue, currentIndex: 0, repeatAll: true)) == [4, 3, 2, 1])
        #expect(PlaybackQueuePlan.previousCandidates(
            queue: queue, currentIndex: 0, repeatAll: false).isEmpty)
        // The current occurrence is never a candidate, but a
        // duplicate copy elsewhere is a different row.
        let duplicates = try [1, 1, 2].map { try track($0) }
        #expect(origins(PlaybackQueuePlan.previousCandidates(
            queue: duplicates, currentIndex: 1, repeatAll: true)) == [0, 2])
        // One song never wraps onto itself; no playhead mirrors
        // previousIndex (wrap only under repeat-all).
        #expect(PlaybackQueuePlan.previousCandidates(
            queue: [queue[0]], currentIndex: 0, repeatAll: true).isEmpty)
        #expect(origins(PlaybackQueuePlan.previousCandidates(
            queue: queue, currentIndex: -1, repeatAll: true)) == [4, 3, 2, 1, 0])
        #expect(PlaybackQueuePlan.previousCandidates(
            queue: queue, currentIndex: -1, repeatAll: false).isEmpty)
        // A stale index past the tail walks from the last row.
        #expect(origins(PlaybackQueuePlan.previousCandidates(
            queue: queue, currentIndex: 9, repeatAll: false)) == [4, 3, 2, 1, 0])
    }

    @MainActor
    @Test func endOfTrackSleepIsBoundToItsSong() {
        // Armed on song 7, a manual skip to song 8 used to carry
        // the stop to song 8's end (and the icon stayed lit).
        let timer = SleepTimer()
        timer.scheduleAtEndOfCurrentTrack(trackID: 7)
        timer.trackDidChange(to: 7)
        #expect(timer.state == .endOfCurrentTrack)
        timer.trackDidChange(to: 8)
        #expect(timer.state == .inactive)
        #expect(!timer.consumeEndOfCurrentTrack(trackID: 8))

        // The armed song ending still stops, exactly once.
        timer.scheduleAtEndOfCurrentTrack(trackID: 7)
        #expect(timer.consumeEndOfCurrentTrack(trackID: 7))
        #expect(timer.state == .inactive)
        #expect(!timer.consumeEndOfCurrentTrack(trackID: 7))

        // Belt and brace: consuming for another song neither
        // stops nor leaves the timer lit for a later lap.
        timer.scheduleAtEndOfCurrentTrack(trackID: 7)
        #expect(!timer.consumeEndOfCurrentTrack(trackID: 8))
        #expect(timer.state == .inactive)

        // A countdown is a wall-clock stop: track changes and
        // end-of-track consumption never void it.
        timer.schedule(afterMinutes: 30)
        timer.trackDidChange(to: 9)
        #expect(timer.state.isActive)
        #expect(!timer.consumeEndOfCurrentTrack(trackID: 9))
        #expect(timer.state.isActive)
        timer.cancel()
    }

    @Test func autoMixOrderLightsOnlyThePlayingDuplicate() {
        // macOS AutoMix: the shuffled queue is empty, so feeding
        // it to the row plan fell back to song identity and every
        // duplicate row lit. The active ordered queue (here the
        // AutoMix order [2, 1, 1], playhead on the second copy
        // of song 1) compares occurrence ordinals instead.
        #expect(!TrackRowCurrentPlan.isCurrent(
            trackID: 1, listIndex: 0, listTrackIDs: [1, 2, 1],
            currentTrackID: 1, currentIndex: 2,
            queueIDs: [1, 2, 1], shuffledQueueIDs: [2, 1, 1],
            listedOrder: false))
        #expect(TrackRowCurrentPlan.isCurrent(
            trackID: 1, listIndex: 2, listTrackIDs: [1, 2, 1],
            currentTrackID: 1, currentIndex: 2,
            queueIDs: [1, 2, 1], shuffledQueueIDs: [2, 1, 1],
            listedOrder: false))
        // The old empty-order input is exactly the fallback that
        // lit both copies; pin it so the snapshot must keep
        // feeding the active order.
        #expect(TrackRowCurrentPlan.isCurrent(
            trackID: 1, listIndex: 0, listTrackIDs: [1, 2, 1],
            currentTrackID: 1, currentIndex: 2,
            queueIDs: [1, 2, 1], shuffledQueueIDs: [],
            listedOrder: false))
    }
}
