import Combine
import Foundation

@MainActor
final class SleepTimer: ObservableObject {
    enum State: Equatable {
        case inactive
        case countdown(deadline: Date)
        case endOfCurrentTrack

        var isActive: Bool {
            self != .inactive
        }
    }

    #if os(macOS)
    @Published private(set) var state: State = .inactive {
        didSet { if state != oldValue { onStateChange?(state) } }
    }
    #else
    @Published private(set) var state: State = .inactive
    #endif

    var onDeadlineReached: (() -> Void)?
    #if os(macOS)
    /// Every change of `state`. The player uses it to drop an already-armed
    /// hand-over the moment "stop after this track" is chosen, and to re-arm
    /// one if that is cancelled — a hand-over would otherwise carry playback
    /// past the end the listener asked to stop at.
    var onStateChange: ((State) -> Void)?
    #endif

    private var deadlineTask: Task<Void, Never>?
    private var generation = 0
    /// The song "stop at the end of the current track" was armed
    /// on. Unbound, a manual skip (or a whole new queue) carried
    /// the stop to whatever song happened to end next, and the
    /// timer icon stayed lit through songs it was never set for.
    private(set) var endOfTrackID: Int?

    func schedule(afterMinutes minutes: Int) {
        // A bad caller value must not crash the player (or overflow
        // minutes * 60); clamp to a sane sleep window.
        let minutes = min(max(minutes, 1), 24 * 60)

        generation &+= 1
        let scheduledGeneration = generation
        deadlineTask?.cancel()
        endOfTrackID = nil

        let seconds = TimeInterval(minutes * 60)
        state = .countdown(deadline: Date.now.addingTimeInterval(seconds))
        deadlineTask = Task { [weak self] in
            do {
                try await Task.sleep(for: .seconds(seconds))
            } catch is CancellationError {
                return
            } catch {
                assertionFailure("Unexpected sleep timer failure: \(error)")
                return
            }

            guard let self,
                  !Task.isCancelled,
                  self.generation == scheduledGeneration else {
                return
            }

            self.deadlineTask = nil
            self.endOfTrackID = nil
            self.state = .inactive
            self.onDeadlineReached?()
        }
    }

    func scheduleAtEndOfCurrentTrack(trackID: Int? = nil) {
        generation &+= 1
        deadlineTask?.cancel()
        deadlineTask = nil
        endOfTrackID = trackID
        state = .endOfCurrentTrack
    }

    func cancel() {
        generation &+= 1
        deadlineTask?.cancel()
        deadlineTask = nil
        endOfTrackID = nil
        state = .inactive
    }

    /// A different song starting voids an end-of-track stop armed
    /// on the previous one; the same song restarting (failure
    /// retry, replay) keeps it. A countdown is a wall-clock stop
    /// and is never voided by a track change.
    func trackDidChange(to trackID: Int) {
        guard state == .endOfCurrentTrack,
              let endOfTrackID, endOfTrackID != trackID else { return }
        cancel()
    }

    func consumeEndOfCurrentTrack(trackID: Int? = nil) -> Bool {
        guard state == .endOfCurrentTrack else { return false }
        // Ending a song the stop was not armed on (it should have
        // been voided at the change; this is the belt to that
        // brace) must not stop playback -- and must not leave the
        // timer lit for a later lap of the armed song either.
        if let endOfTrackID, let trackID, endOfTrackID != trackID {
            cancel()
            return false
        }
        cancel()
        return true
    }
}
