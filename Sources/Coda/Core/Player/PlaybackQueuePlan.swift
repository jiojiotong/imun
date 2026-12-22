import Foundation

/// Where the current queue came from — used for scrobbling and UI affordances.
enum PlaySource: Codable, Equatable {
    case playlist(Int)
    case album(Int)
    case artist(Int)
    case daily
    case cloud
    case none
    case qishuiFeed(QishuiFeedState, playlistID: Int?)

    var sourceID: Int {
        switch self {
        case .playlist(let id), .album(let id), .artist(let id): return id
        case .qishuiFeed(_, let playlistID): return playlistID ?? 0
        default: return 0
        }
    }

    var qishuiFeed: QishuiFeedState? {
        if case .qishuiFeed(let feed, _) = self { return feed }
        return nil
    }

    func withQishuiFeed(_ feed: QishuiFeedState) -> Self {
        guard case .qishuiFeed(_, let playlistID) = self else { return self }
        return .qishuiFeed(feed, playlistID: playlistID)
    }
}

extension PlayContext {
    var source: PlaySource {
        switch kind {
        case .playlist: return .playlist(id)
        case .album: return .album(id)
        case .artist: return .artist(id)
        case .daily: return .daily
        case .cloud: return .cloud
        default: return .none
        }
    }

    /// The saved download collection this place maps to, if it can be one.
    var downloadCollectionID: String? {
        switch kind {
        case .playlist: return "playlist:\(id)"
        case .album: return "album:\(id)"
        default: return nil
        }
    }
}

struct PlaybackQueueCandidate: Equatable {
    enum Origin: Equatable { case inserted(Int), queue(Int), fm(Int) }
    let track: Track
    let origin: Origin
}

enum PlaybackQueuePlan {
    /// Which occurrence a click starts. Identical duplicate rows
    /// are equal values, so resolving the clicked track by value
    /// (`firstIndex(of:)`) always landed on the first copy: tapping
    /// the second copy in a playlist started the first, and the
    /// queue then replayed the duplicate as its next song. A caller
    /// that knows the row passes its index; it is honoured only
    /// while it still names the same song, so a stale index from a
    /// list that changed under the tap falls back to value lookup.
    static func startIndex(tracks: [Track], startAt track: Track?,
                           startAtIndex: Int?) -> Int {
        if let startAtIndex, tracks.indices.contains(startAtIndex),
           track == nil || tracks[startAtIndex].id == track?.id {
            return startAtIndex
        }
        let startTrack = track ?? tracks[0]
        return tracks.firstIndex(of: startTrack)
            ?? tracks.firstIndex(where: { $0.id == startTrack.id }) ?? 0
    }

    /// Commits the edited future order into one queue. Priority entries become
    /// ordinary queue entries so dragging across that boundary changes playback
    /// order too. The current song, history, and undisplayed tail stay intact.
    static func reorderingUpcoming(queue: [Track], currentIndex: Int, inserted: [Track],
                                   from offsets: IndexSet, to destination: Int,
                                   repeatAll: Bool = false) -> [Track]? {
        guard queue.indices.contains(currentIndex), !offsets.isEmpty else { return nil }
        // The panel's rows are `next(...)`: priority entries, the tail,
        // and under repeat-all the wrap rows back through the current
        // song. Editing only the tail rejected every drag that touched
        // (or landed among) a wrap row, so edit the displayed list.
        let displayed = inserted + Array(queue.dropFirst(currentIndex + 1))
            + (repeatAll ? Array(queue.prefix(currentIndex + 1)) : [])
        guard offsets.allSatisfy({ displayed.indices.contains($0) }),
              (0...displayed.count).contains(destination) else { return nil }
        // The last wrap row is the current song's next-cycle copy. It
        // cannot move within one cycle (that would need a duplicate);
        // the caller reports that instead of silently reverting.
        if repeatAll, offsets.contains(displayed.count - 1) { return nil }
        // Dropping past that copy lands just before it.
        let destination = repeatAll ? min(destination, displayed.count - 1) : destination
        let moving = offsets.map { displayed[$0] }
        var reordered = displayed.enumerated().filter { !offsets.contains($0.offset) }.map(\.element)
        let insertion = destination - offsets.filter { $0 < destination }.count
        reordered.insert(contentsOf: moving, at: insertion)
        guard repeatAll else {
            return Array(queue.prefix(currentIndex + 1)) + reordered
        }
        // Rebuild the cycle with the current song still at
        // `currentIndex`: the rows after it in the new order follow
        // it, the rest wrap to the head. `reordered` ends with the
        // current copy, so dropping it leaves every other row once.
        let others = Array(reordered.dropLast())
        return Array(others.suffix(currentIndex)) + [queue[currentIndex]]
            + Array(others.prefix(others.count - currentIndex))
    }

    /// Reorders only the priority ("play next") entries, in place.
    /// `reorderingUpcoming` needs a queue row for the playhead, so
    /// a queue panel whose rows are all priority entries -- the
    /// current song itself arrived via play-next over an empty
    /// queue, `currentIndex == -1` -- rejected every drag and the
    /// rows snapped back with no explanation. Keeping the entries
    /// as priority entries (instead of promoting them into the
    /// queue) preserves the interrupted-song history `previous()`
    /// walks after the first of them starts.
    static func reorderingInserted(_ inserted: [Track], from offsets: IndexSet,
                                   to destination: Int) -> [Track]? {
        guard !offsets.isEmpty,
              offsets.allSatisfy({ inserted.indices.contains($0) }),
              (0...inserted.count).contains(destination) else { return nil }
        let moving = offsets.map { inserted[$0] }
        var reordered = inserted.enumerated()
            .filter { !offsets.contains($0.offset) }.map(\.element)
        let insertion = destination - offsets.filter { $0 < destination }.count
        reordered.insert(contentsOf: moving, at: insertion)
        return reordered
    }

    /// Where an inserted current song belongs in the listed queue:
    /// right after the song it interrupted. `currentIndex` names
    /// the interrupted row in the *active* order, so using it as a
    /// listed index (the old splice) dropped the insert at an
    /// arbitrary listed slot whenever shuffle was on -- turning
    /// shuffle off then skipped or replayed listed songs. The
    /// interrupted song is the history entry recorded for this
    /// insert, else the active row at `currentIndex`; its
    /// occurrence ordinal among duplicates carries over to the
    /// listed order. Falls back to the old slot when neither
    /// names a queue song.
    static func insertedCurrentSlot(queue: [Track], activeQueue: [Track],
                                    currentIndex: Int, currentID: Int,
                                    historyTrackID: Int?, historyQueueIndex: Int?,
                                    historyForTrackID: Int?) -> Int {
        let fallback = min(max(0, currentIndex) + 1, queue.count)
        let interrupted: (id: Int, activeIndex: Int)?
        if let historyTrackID, let historyQueueIndex,
           historyForTrackID == currentID {
            interrupted = (historyTrackID, historyQueueIndex)
        } else if activeQueue.indices.contains(currentIndex),
                  activeQueue[currentIndex].id != currentID {
            interrupted = (activeQueue[currentIndex].id, currentIndex)
        } else {
            interrupted = nil
        }
        guard let interrupted else { return fallback }
        let occurrence = activeQueue.prefix(max(0, interrupted.activeIndex + 1))
            .filter { $0.id == interrupted.id }.count - 1
        let copies = queue.indices.filter { queue[$0].id == interrupted.id }
        guard copies.indices.contains(occurrence) else { return fallback }
        return copies[occurrence] + 1
    }

    /// Rows the queue header counts: the current song plus the
    /// upcoming list. Under repeat-all the upcoming list already
    /// ends with the current song's next-cycle copy, so adding the
    /// current song again double-counted it (a 4-song loop read
    /// "5 首"); an inserted current song is not in that list and
    /// still counts once.
    static func displayTotal(upcomingCount: Int, hasCurrent: Bool,
                             upcomingIncludesCurrentCopy: Bool) -> Int {
        let base = max(upcomingCount, 0)
        guard hasCurrent, !upcomingIncludesCurrentCopy, base < Int.max else { return base }
        return base + 1
    }

    /// A fresh shuffle cycle: the whole queue re-shuffled, with the
    /// song that just finished kept out of the head slot when any
    /// other song exists, so repeat-all + shuffle neither replays
    /// the same order every cycle nor repeats the last song across
    /// the seam. Duplicate copies of the finished song may still
    /// appear later in the cycle.
    static func reshuffledCycle(_ queue: [Track], avoidingFirstID: Int?) -> [Track] {
        var cycle = queue.shuffled()
        if let avoidingFirstID, cycle.count > 1, cycle[0].id == avoidingFirstID,
           let swap = cycle.indices.dropFirst().first(where: { cycle[$0].id != avoidingFirstID }) {
            cycle.swapAt(0, swap)
        }
        return cycle
    }

    /// The same fresh cycle, deterministically from `seed`: the
    /// swipe-up page previews the song a manual next at the
    /// shuffle tail would start, and a cycle re-rolled with
    /// `shuffled()` inside the advance landed on a different song
    /// than the preview page the listener just slid up. Preview
    /// and advance compute the identical cycle from the player's
    /// seed; the seed advances once a cycle is consumed, so each
    /// lap still gets a new order.
    static func reshuffledCycle(_ queue: [Track], avoidingFirstID: Int?,
                                seed: UInt64) -> [Track] {
        var cycle = queue
        var state = seed &+ 0x9E37_79B9_7F4A_7C15
        func nextRandom() -> UInt64 {
            state &+= 0x9E37_79B9_7F4A_7C15
            var z = state
            z = (z ^ (z >> 30)) &* 0xBF58_476D_1CE4_E5B9
            z = (z ^ (z >> 27)) &* 0x94D0_49BB_1331_11EB
            return z ^ (z >> 31)
        }
        if cycle.count > 1 {
            for index in stride(from: cycle.count - 1, through: 1, by: -1) {
                let swap = Int(nextRandom() % UInt64(index + 1))
                if swap != index { cycle.swapAt(index, swap) }
            }
        }
        if let avoidingFirstID, cycle.count > 1, cycle[0].id == avoidingFirstID,
           let swap = cycle.indices.dropFirst().first(where: { cycle[$0].id != avoidingFirstID }) {
            cycle.swapAt(0, swap)
        }
        return cycle
    }

    /// The offline wrap picked its first song from the wrap rows;
    /// that song heads a re-shuffled cycle of the rest, so the new
    /// cycle is not the old order replayed.
    static func reshuffledCycle(keepingFirstAt index: Int, in queue: [Track]) -> [Track] {
        guard queue.indices.contains(index) else { return queue }
        var rest = queue
        let first = rest.remove(at: index)
        rest.shuffle()
        return [first] + rest
    }

    /// One bounded pass through the actual order. The original queue is never
    /// sorted or filtered to produce an offline view of it.
    static func next(queue: [Track], currentIndex: Int, inserted: [Track], fm: [Track],
                     isFM: Bool, repeatAll: Bool, limit: Int = .max) -> [PlaybackQueueCandidate] {
        guard limit > 0 else { return [] }
        if isFM { return fm.prefix(limit).enumerated().map { .init(track: $0.element, origin: .fm($0.offset)) } }
        var result = inserted.prefix(limit).enumerated().map { PlaybackQueueCandidate(track: $0.element, origin: .inserted($0.offset)) }
        let start = currentIndex < 0 ? 0 : min(queue.count, currentIndex + 1)
        for index in queue.indices.dropFirst(start).prefix(limit - result.count) {
            result.append(.init(track: queue[index], origin: .queue(index)))
        }
        if repeatAll, queue.indices.contains(currentIndex) {
            for index in (0...currentIndex).prefix(limit - result.count) {
                result.append(.init(track: queue[index], origin: .queue(index)))
            }
        }
        return result
    }

    /// The rows an offline "previous" may land on, nearest first:
    /// backwards from the playhead, wrapping under repeat-all,
    /// never the current occurrence itself (a duplicate copy
    /// elsewhere is a different row and stays reachable, matching
    /// `PlaybackAdvancePlan.previousIndex`). Offline next already
    /// scanned forwards for a downloaded song; previous had no
    /// scan at all, so it started the immediate neighbour, hit
    /// the missing-offline stop, and killed the song that was
    /// playing instead of stepping further back to a downloaded
    /// one (or staying put when there is none).
    static func previousCandidates(queue: [Track], currentIndex: Int,
                                   repeatAll: Bool) -> [PlaybackQueueCandidate] {
        guard queue.count > 1 else { return [] }
        let indices: [Int]
        if currentIndex < 0 {
            // No playhead: `previousIndex` wraps to the tail under
            // repeat-all and refuses otherwise; mirror it.
            indices = repeatAll ? Array(queue.indices.reversed()) : []
        } else {
            var walk = Array(stride(from: min(currentIndex, queue.count) - 1,
                                    through: 0, by: -1))
            if repeatAll, currentIndex < queue.count {
                walk += stride(from: queue.count - 1,
                               through: currentIndex + 1, by: -1)
            }
            indices = walk
        }
        return indices.map { .init(track: queue[$0], origin: .queue($0)) }
    }

    /// The candidates an offline advance may land on. Under
    /// repeat-all the wrap rows end with the current song's own
    /// copy, so when it is the only downloaded song the scan
    /// walked the whole queue and landed back on it: a manual
    /// swipe restarted the same song (with a "skipped N" toast)
    /// instead of reporting no next downloaded song. A manual
    /// advance therefore never lands on the current occurrence;
    /// a natural EOF still may, so a one-song repeat-all queue
    /// keeps looping offline. The failure-skip exclusion drops
    /// the current row whatever it holds, as before. An insert
    /// interlude's interrupted row is a different song and
    /// stays reachable.
    static func offlineCandidates(_ candidates: [PlaybackQueueCandidate],
                                  currentIndex: Int, currentID: Int?,
                                  userInitiated: Bool,
                                  excludingFailedCurrent: Bool) -> [PlaybackQueueCandidate] {
        guard excludingFailedCurrent || userInitiated else { return candidates }
        return candidates.filter { candidate in
            guard candidate.origin == .queue(currentIndex) else { return true }
            if excludingFailedCurrent { return false }
            return candidate.track.id != currentID
        }
    }
}

/// How far ahead the song cache fills while the network is free: a few songs,
/// a short stretch of listening, and a bounded number of bytes.
struct PrefetchLimits: Equatable {
    var tracks = 5
    var seconds: TimeInterval = 20 * 60
    var bytes: Int64 = 100_000_000

    /// Unmetered (WiFi) playback: the next five tracks land on
    /// the phone ahead of time, and the window rolls -- each
    /// song played admits one more at the tail (the player
    /// re-asks on every track change and the prefetcher keeps
    /// the overlap instead of restarting it). The duration and
    /// byte budgets are sized to actually admit five ordinary
    /// songs (five 8-minute tracks, five lossless files at the
    /// per-entry ceiling): the old 24-minute / 192MB budget
    /// would have cut the window back to three or four before
    /// the track cap ever bound. The cache's own LRU limit
    /// still bounds total storage.
    static let playback = Self(tracks: 5, seconds: 40 * 60, bytes: 320_000_000)

    /// Metered (cellular) playback: the next three tracks,
    /// rolling the same way. Deliberately narrower than WiFi --
    /// these are speculative bytes if listening stops early --
    /// but wider than the old next-song-only window, under
    /// which skipping twice on cellular landed on a song that
    /// existed at best as a server-side address and buffered
    /// like a cold song. Low Data Mode and Low Power still
    /// land nothing (the player gates on `permitsMetered`).
    static let cellular = Self(tracks: 3, seconds: 24 * 60, bytes: 192_000_000)

    /// The staged opening's first stage, on any network: the
    /// next song alone starts landing a few seconds into the
    /// current one; the full window (five on WiFi, three on
    /// cellular) widens the same window at 10s. Not a network
    /// policy -- `cellular` above is.
    static let nextOnly = Self(tracks: 1, seconds: 24 * 60, bytes: 64_000_000)

    /// A playlist / mode queue that has just appeared but is not
    /// playing yet: its first three songs land on the phone ahead
    /// of the tap, so play-all and an early row are local files,
    /// not a resolve plus CDN buffering. Kept at three, not the
    /// playback window's five: browsing is speculative in a way
    /// playing is not, and the head widens into the full window
    /// the moment it starts playing. Unmetered links only (the
    /// player gates it): browsing must not spend cellular bytes
    /// on songs that may never be tapped.
    static let head = Self(tracks: 3, seconds: 24 * 60, bytes: 192_000_000)

    func window(_ candidates: [Track]) -> [Track] {
        // A NaN/negative budget admitted only the first track (or
        // none) forever; treat it as the default window's budget.
        let seconds = seconds.isFinite && seconds > 0 ? seconds : Self.playback.seconds
        var result: [Track] = []
        var duration: TimeInterval = 0
        for track in candidates {
            guard result.count < tracks else { break }
            // Unknown duration is missing metadata, not excess:
            // it used to empty the whole window (the server warm
            // still fired, the phone downloaded nothing). Count
            // it as zero; the track cap still bounds the window.
            let trackDuration = track.duration.isFinite && track.duration > 0
                ? track.duration : 0
            // The very next track is always in, even if it alone
            // exceeds the duration budget: a 25-minute next song
            // used to leave the window empty and land cold.
            guard result.isEmpty || duration + trackDuration <= seconds else { break }
            result.append(track)
            duration += trackDuration
        }
        return result
    }
}

/// When the local cache-fill window opens during the current song.
///
/// It used to open 90 seconds from the end, so an early manual skip
/// always landed on a song that existed at best as a server-side
/// address: the switch still paid a resolve plus CDN buffering even
/// though the server warm-up had long finished. The window is now
/// staged. The next song alone starts landing a few seconds in --
/// the current stream is sounding (the player's buffering gate
/// holds the fill until then, and suspends it outright whenever
/// the stream starves), its start cushion is built, and the
/// transfer runs in the background network lane that yields to
/// the stream; opening the full window at 2s with the next song
/// at the default service type is what starved the stream into
/// play-two-seconds-then-stall. The full window opens
/// at 10s, widening the same window without restarting the next
/// song's transfer. A current song playing from a local file has
/// no stream to protect, so the player opens the full window at
/// once. The 90-seconds-from-the-end point remains the latest
/// the window opens (a seek or resume landing deep in the song,
/// a short song).
enum PrefetchWindowPlan {
    /// Seconds of playback before the next song alone starts
    /// landing on a long song.
    static let nextOpenSeconds: TimeInterval = 3
    /// Seconds of playback before the full window opens on a long song.
    static let earlyOpenSeconds: TimeInterval = 10
    /// The window opens no later than this long before the end.
    static let latestOpenBeforeEnd: TimeInterval = 90

    /// Playback position at which the window opens. Songs no longer
    /// than the latest-open margin (and unknown durations, where
    /// the old gate also let the fill start at once) open
    /// immediately; the buffering gate in the player still holds
    /// the first download until the current stream is sounding.
    static func openThreshold(duration: TimeInterval) -> TimeInterval {
        guard duration.isFinite, duration > latestOpenBeforeEnd else { return 0 }
        return min(earlyOpenSeconds, max(5, duration - latestOpenBeforeEnd))
    }

    static func shouldOpen(position: TimeInterval, duration: TimeInterval) -> Bool {
        position.isFinite && position >= openThreshold(duration: duration)
    }

    /// The staged opening: the next song alone may start landing
    /// before the full window. Never later than the full window
    /// itself (short songs open everything at once).
    static func shouldOpenNext(position: TimeInterval, duration: TimeInterval) -> Bool {
        position.isFinite
            && position >= min(nextOpenSeconds, openThreshold(duration: duration))
    }
}

struct OfflineQueueSelection {
    let candidate: PlaybackQueueCandidate
    /// Nil when the song sits in the platform's song cache rather than a download.
    let lease: OfflinePlaybackLease?
    let skipped: Int
}

enum OfflineQueueSelector {
    /// The first upcoming song that is on this device: downloaded, or else
    /// held by the song cache.
    static func firstAvailable(_ candidates: [PlaybackQueueCandidate], scope: String?, quality: String,
                               store: OfflineStore, isCached: (Int) async -> Bool) async throws -> OfflineQueueSelection? {
        for (skipped, candidate) in candidates.enumerated() {
            try Task.checkCancellation()
            if let scope, let lease = try await store.acquire(accountScope: scope, trackID: candidate.track.id, preferredQuality: quality) {
                if Task.isCancelled { try? await store.release(lease); throw CancellationError() }
                return .init(candidate: candidate, lease: lease, skipped: skipped)
            }
            if await isCached(candidate.track.id) {
                try Task.checkCancellation()
                return .init(candidate: candidate, lease: nil, skipped: skipped)
            }
        }
        return nil
    }
}

struct OfflinePlaybackIssue: Identifiable {
    enum Kind { case missingTrack, emptyQueue }
    let id = UUID()
    let kind: Kind
    let trackName: String?
}

/// Resolves a place from what is on this device before asking the network: a
/// playlist snapshot saved for offline browsing, or the songs downloaded from
/// that place. Both players share it.
@MainActor
enum OfflineContextResolver {
    typealias Resolution = (tracks: [Track], source: PlaySource)

    static func resolve(_ context: PlayContext, offline: Bool,
                        online: () async throws -> Resolution?) async throws -> Resolution? {
        let downloads = DownloadManager.shared
        let scope = AccountStore.shared.offlineScope
        await downloads.start()
        guard scope == AccountStore.shared.offlineScope else { throw CancellationError() }
        if context.kind == .playlist, let scope,
           let saved = await PlaylistSnapshotStore.shared.load(id: context.id, scope: scope) {
            guard scope == AccountStore.shared.offlineScope else { throw CancellationError() }
            let summary = AccountStore.shared.userPlaylists.first { $0.id == context.id }
            if offline || !saved.needsBackgroundRefresh(summary: summary),
               !saved.detail.tracks.isEmpty || saved.isComplete {
                return (saved.detail.tracks, .playlist(context.id))
            }
        }
        let liked = context.kind == .playlist && AccountStore.shared.likedSongsPlaylist?.id == context.id
            ? AccountStore.shared.likedTrackIDs : []
        // The manager may still be switching accounts; then it has nothing to offer.
        let local = downloads.accountScope == scope ? downloads.localTracks(for: context, likedTrackIDs: liked) : []
        if offline {
            if !local.isEmpty { return (local, context.source) }
            throw URLError(.notConnectedToInternet)
        }
        do {
            if context.kind == .playlist, scope != nil {
                // Loading through the model saves the snapshot for offline browsing;
                // without an account scope it has nowhere to save and loads nothing.
                let model = PlaylistContent(playlistID: context.id)
                await model.load()
                guard model.detail != nil, !model.tracks.isEmpty || model.detail?.trackCount == 0 else {
                    throw URLError(.cannotLoadFromNetwork)
                }
                return (model.tracks, .playlist(context.id))
            }
            return try await online()
        } catch {
            guard !Task.isCancelled else { throw CancellationError() }
            // Nothing online but something stored: the downloads beat an error.
            if !local.isEmpty { return (local, context.source) }
            throw error
        }
    }
}

/// What "next" and "previous" do, decided once for both players. The players
/// only carry the step out: their engines differ, the queue rules do not.
enum PlaybackAdvancePlan {
    enum Next: Equatable {
        /// Offline: pick the first upcoming song stored on this device.
        case offline
        case personalFM
        /// Play the head of the "play next" list.
        case playNext
        case queue(index: Int)
        /// The Qishui stream ran out of loaded songs but has more to give.
        case loadMoreQishui(QishuiFeedState)
        /// A Qishui batch is already loading and advances when it lands.
        case waitForQishui
        /// Past the last song with nothing to wrap to.
        case endOfQueue
        case idle
    }

    /// - Parameter offlineHasCandidates: offline, and some upcoming song exists
    ///   to scan for a stored copy.
    static func next(queueCount: Int, currentIndex: Int, hasPlayNext: Bool, isFM: Bool,
                     offlineHasCandidates: Bool, repeatMode: RepeatMode,
                     qishuiFeed: QishuiFeedState?, isLoadingQishuiFeed: Bool,
                     appendExpected: Bool = false) -> Next {
        if offlineHasCandidates { return .offline }
        if isFM { return .personalFM }
        if hasPlayNext { return .playNext }
        guard queueCount > 0 else { return .idle }
        if currentIndex < 0 { return .queue(index: 0) }
        let index = currentIndex + 1
        if index < queueCount { return .queue(index: index) }
        if let qishuiFeed, qishuiFeed.hasMore || qishuiFeed.isScene {
            return isLoadingQishuiFeed ? .waitForQishui : .loadMoreQishui(qishuiFeed)
        }
        // An endless feed (mode/radio) refilling this queue owns
        // the tail: repeat-all wrapping to the head here replayed
        // the batch while the refill was still in flight, and the
        // appended songs then sat behind a whole lap. The drained
        // end-of-queue path arms the append resume instead; once
        // the feed stops, repeat-all wraps as before.
        if appendExpected { return .endOfQueue }
        // A Qishui stream never wraps back to songs it already recommended.
        guard repeatMode == .all, qishuiFeed == nil else { return .endOfQueue }
        return .queue(index: 0)
    }

    /// Previous always changes tracks, regardless of elapsed playback time.
    /// At the queue start it wraps only when there is another track to play.
    static func previousIndex(queueCount: Int, currentIndex: Int, isFM: Bool,
                              repeatMode: RepeatMode) -> Int? {
        guard !isFM, queueCount > 0 else { return nil }
        if currentIndex <= 0 {
            guard repeatMode == .all, queueCount > 1 else { return nil }
            return queueCount - 1
        }
        let index = min(currentIndex, queueCount) - 1
        if index >= 0 { return index }
        guard repeatMode == .all, queueCount > 1 else { return nil }
        return queueCount - 1
    }

    /// Keeps recent songs out of the next Qishui batch while allowing the
    /// stream to recommend an older song again after a long session.
    static func qishuiExclusions(queue: [Track], playNext: [Track], current: Track?) -> [Track] {
        Array(queue.suffix(200)) + playNext + [current].compactMap { $0 }
    }
}

/// What a song that could not play does next, decided once so the
/// resolve-failure, engine-load-failure and timeout paths all end
/// the same way: skip while the listener still wants playback and
/// the failure streak is short, otherwise stop in a state the
/// listener can retry from. The streak bound is what keeps a queue
/// of dead songs (or repeat-all over one dead song) from skipping
/// forever; reaching it is a stop with a reason, never a silent
/// pause at 0:00.
enum PlaybackFailurePlan {
    static let maxConsecutiveFailures = 5

    enum Action: Equatable {
        /// Counted failure, streak below the bound: advance.
        case skipToNext
        /// Streak bound reached: stop and say so.
        case stopAfterStreak
        /// Playback intent is already off (paused, interruption
        /// without resume): do not advance over the listener, but
        /// still report the failure as retryable.
        case stopRetryable
    }

    /// - Parameter consecutiveFailures: the streak including the
    ///   failure being handled.
    static func action(consecutiveFailures: Int, wantsPlayback: Bool) -> Action {
        guard wantsPlayback else { return .stopRetryable }
        return max(consecutiveFailures, 1) < maxConsecutiveFailures ? .skipToNext : .stopAfterStreak
    }
}

/// Mid-play buffering that never recovers. The deck's load timeout
/// only covers a load that never settles; a stream that loaded, then
/// stalls (dead CDN connection, network gone without an error, a
/// seek into an unbuffered region that never arrives) sat in the
/// buffering state forever -- spinner up, position frozen, no
/// failure path ever ran. One episode of buffering with no position
/// progress for this long is a stream failure and goes through the
/// same retry/skip/stop paths as an engine error. Above the deck's
/// 15-second load timeout so a slow initial load still settles (or
/// fails) there first, and long enough that a weak network that is
/// still delivering -- position advancing, or buffering that ends --
/// never trips it. Paused and interrupted playback never counts:
/// the caller resets the episode instead of arming it.
enum PlaybackStallPlan {
    static let timeout: TimeInterval = 20

    /// Whether this buffering episode has stalled long enough to
    /// fail the stream. `positionAdvanced` re-anchors the episode:
    /// a stream still delivering audio is slow, not dead.
    static func shouldFail(bufferingFor elapsed: TimeInterval,
                           positionAdvanced: Bool) -> Bool {
        // NaN elapsed never reached the timeout and the spinner
        // stayed forever; a non-finite clock is a stalled stream.
        !positionAdvanced && (!elapsed.isFinite || elapsed >= timeout)
    }
}

/// A loaded item sitting paused while playback intent is on. The
/// buffering watchdog requires the loading state, so this state --
/// intent flipped during install, a resume the deck refused, a
/// non-EOF finish swallowed by the deck -- froze at 0:00 forever
/// with no failure path. One nudge first (a refused resume often
/// accepts a second later), then the ordinary failure paths.
enum PlaybackPausedIntentPlan {
    static let nudgeAfter: TimeInterval = 1
    static let failAfter: TimeInterval = 4

    enum Action: Equatable {
        case wait
        case nudge
        case fail
    }

    static func action(pausedFor elapsed: TimeInterval, nudged: Bool) -> Action {
        if !elapsed.isFinite || elapsed >= failAfter { return .fail }
        if !nudged, elapsed >= nudgeAfter { return .nudge }
        return .wait
    }
}

/// A deck reporting `.playing` whose clock never moves. The
/// buffering watchdog requires `.loading` and the paused-intent
/// watchdog requires `.paused`, so a renderer that settled into
/// "playing" without advancing frames (the internal `.running`
/// state maps to `.playing`) froze at 0:00 with a pause icon and
/// no failure path. Movement re-anchors; one resume nudge first,
/// then the ordinary failure paths. The windows are long because
/// a legitimately slow rate still moves the clock measurably.
enum PlaybackFrozenClockPlan {
    static let nudgeAfter: TimeInterval = 6
    static let failAfter: TimeInterval = 10

    enum Action: Equatable {
        case wait
        case nudge
        case fail
    }

    static func action(frozenFor elapsed: TimeInterval, nudged: Bool,
                       positionMoved: Bool) -> Action {
        if positionMoved { return .wait }
        if !elapsed.isFinite || elapsed >= failAfter { return .fail }
        if !nudged, elapsed >= nudgeAfter { return .nudge }
        return .wait
    }
}

/// How much of the current song has actually sounded, for ending a
/// failure streak. Position alone is not proof: a song resumed or
/// seeked to 4:59 and dying a second later cleared the streak on
/// its first clock sample, so a queue of streams that each die
/// seconds in could skip forever under repeat-all. Only small
/// forward steps while advancing count; seeks, resumes and clock
/// gaps (background suspension) move the anchor without counting.
struct PlayedSecondsTracker {
    static let streakResetSeconds: TimeInterval = 5

    private(set) var playedSeconds: TimeInterval = 0
    private var lastPosition: TimeInterval?

    mutating func reset() {
        playedSeconds = 0
        lastPosition = nil
    }

    /// Feeds one clock sample; returns true once the song has
    /// actually played long enough to end a failure streak.
    mutating func sample(position: TimeInterval, advancing: Bool) -> Bool {
        // A NaN/inf sample used to become the anchor and poison
        // the next real delta too; keep the last finite anchor.
        defer { if position.isFinite { lastPosition = position } }
        guard advancing, position.isFinite, let lastPosition else {
            return playedSeconds >= Self.streakResetSeconds
        }
        let delta = position - lastPosition
        // Clock samples arrive every ~33ms; a step over a second is
        // a seek or a suspension gap, not a second of audio.
        if delta > 0, delta <= 1 {
            playedSeconds += delta
        }
        return playedSeconds >= Self.streakResetSeconds
    }
}

/// Refills an empty personal FM list: up to three tries, a second apart.
@MainActor
enum PersonalFMRefill {
    enum Result: Equatable {
        case loaded([Track])
        case failed
        /// Another request or a mode change replaced this one.
        case superseded
    }

    static func load(fetch: () async throws -> [Track] = { try await NeteaseAPI.personalFM() },
                     retryDelay: Duration = .seconds(1),
                     isCurrent: () -> Bool) async -> Result {
        for attempt in 0..<3 {
            if Task.isCancelled { return .superseded }
            let tracks = try? await fetch()
            if Task.isCancelled { return .superseded }
            guard isCurrent() else { return .superseded }
            if let tracks, !tracks.isEmpty { return .loaded(tracks) }
            if attempt < 2 {
                try? await Task.sleep(for: retryDelay >= .zero ? retryDelay : .zero)
                if Task.isCancelled { return .superseded }
                guard isCurrent() else { return .superseded }
            }
        }
        ToastCenter.shared.show(String(localized: "获取私人漫游数据失败"))
        return .failed
    }
}

/// How watchdog episodes accumulate time. The clock sampler runs
/// at 33ms in the foreground but iOS suspends it with the app:
/// on the lock screen samples can land seconds (or, after a long
/// suspension, an hour) apart. Wall-clock episodes failed both
/// ways -- the frozen-clock watchdog re-anchored on every
/// >2s gap, so a deck frozen in the background never accumulated
/// an episode and never failed, while the buffering and
/// paused-intent watchdogs counted the whole suspended span and
/// failed the stream on the first sample after wake, with no
/// nudge. Crediting each sample at most a bounded slice fixes
/// both: a frozen deck still accumulates toward failure across
/// sparse samples, and one wake-up sample cannot spend the
/// whole timeout at once.
enum PlaybackWatchdogPlan {
    /// Most stall time one clock sample may credit. Well above
    /// the foreground sampling period (33ms playing, 500ms idle)
    /// so foreground episodes keep real time, far below any
    /// watchdog timeout so a suspension gap alone cannot trip one.
    static let maxSampleCredit: TimeInterval = 2

    static func creditedElapsed(previous: TimeInterval, gap: TimeInterval) -> TimeInterval {
        let base = previous.isFinite ? max(previous, 0) : 0
        // A non-finite gap is a broken clock, not an infinite
        // stall: credit the same bounded slice as a long gap.
        let credit = gap.isFinite ? min(max(gap, 0), maxSampleCredit) : maxSampleCredit
        return base + credit
    }
}

/// The swipe-up-to-next page's claim and advance decisions.
/// A fast flick leaves the finger after ~30pt of travel: the old
/// advance rule also required >48pt of travel, so the flick
/// bounced back and the page felt stuck. A diagonal swipe-up
/// (45 degrees) never claimed the page at all under the old
/// 1.25 dominance ratio, so it did not even follow the finger.
/// Horizontal gestures (scrubber, sliders) stay unclaimed: they
/// are dx-dominant, which the claim rule still refuses.
enum UpNextSwipePlan {
    static func claims(dx: Double, dy: Double) -> Bool {
        // Thumb arcs drift sideways: requiring strict vertical
        // dominance dropped clear diagonal swipe-ups. A mostly
        // horizontal scrub still fails this ratio.
        dy < -8 && abs(dy) > abs(dx) * 0.6
    }

    /// Whether this drag must also swallow the tap of whatever
    /// button it started on. The page follows the finger 1:1, so
    /// the finger never leaves that button's bounds and SwiftUI
    /// fires its action on release however far the swipe
    /// travelled: a swipe starting on the lyric capsule or the
    /// lyrics toggle landed on the lyrics page, one starting on
    /// the artwork opened the album. The downward arm covers the
    /// swipe-down-to-dismiss surface, which follows the finger
    /// the same way. This must accept every drag `claims`
    /// accepts -- the old album-only guard used a stricter 0.8
    /// ratio, so a diagonal swipe could claim and advance the
    /// page while its tap still went through.
    static func suppressesTap(dx: Double, dy: Double) -> Bool {
        claims(dx: dx, dy: dy) || (dy > 8 && dy > abs(dx) * 0.6)
    }

    static func shouldAdvance(distance: Double, predictedDistance: Double,
                              pageHeight: Double) -> Bool {
        guard pageHeight.isFinite, pageHeight > 0,
              distance.isFinite, distance > 0 else { return false }
        // A deliberate upward drag of ~50pt is a swipe, not a
        // peek: the old 16%-of-page line (~130pt) bounced
        // medium swipes back onto the same song.
        if distance > max(48, pageHeight * 0.07) { return true }
        return distance > 16 && predictedDistance.isFinite
            && predictedDistance > pageHeight * 0.18
    }

    /// The release decision, from the final translation as well
    /// as the claim state. A fast flick can lift before any
    /// delivered `onChanged` sample claims the page (the first
    /// sample starts diagonal, the rest coalesce), and the old
    /// release path dropped it on `wasClaimed` alone even when
    /// the final translation was a clear upward swipe -- the
    /// page never moved and the same song kept playing. The
    /// queued-swipe path already re-checked the final
    /// translation; the first swipe now does too. A drag that
    /// ends at or below its start never advances, however far
    /// the stale offset had travelled.
    static func shouldAdvanceOnEnd(wasClaimed: Bool, dx: Double, dy: Double,
                                   dragOffset: Double, predictedDistance: Double,
                                   pageHeight: Double) -> Bool {
        guard dy.isFinite, dy < 0, wasClaimed || claims(dx: dx, dy: dy) else {
            return false
        }
        return shouldAdvance(distance: max(dragOffset, -dy),
                             predictedDistance: predictedDistance,
                             pageHeight: pageHeight)
    }
}

/// Personal FM refill hygiene. The feed can hand back the song
/// that is already playing (or one already queued): appending
/// it verbatim made the next swipe restart the same song, and
/// a duplicate inside one batch did the same a swipe later.
enum PersonalFMPlan {
    static func fresh(_ batch: [Track], currentID: Int?,
                      upcoming: [Track]) -> [Track] {
        var seen = Set(upcoming.map(\.id))
        if let currentID { seen.insert(currentID) }
        return batch.filter { seen.insert($0.id).inserted }
    }
}

/// Which list row is the playing song. A list that is the queue
/// lights only the occurrence at the playhead, so duplicates do
/// not all light at once -- but the playhead row is the
/// *interrupted* song while a play-next insert is playing
/// (`currentIndex` still points at it), and lighting it claimed
/// a song that was not sounding. The current track's id must
/// match before the occurrence logic applies; any other list
/// falls back to song identity.
enum TrackRowCurrentPlan {
    static func isCurrent(trackID: Int, listIndex: Int?, listTrackIDs: [Int]?,
                          currentTrackID: Int?, currentIndex: Int,
                          queueIDs: [Int], shuffledQueueIDs: [Int],
                          listedOrder: Bool) -> Bool {
        if let listIndex, let listTrackIDs,
           listTrackIDs == queueIDs,
           listTrackIDs.indices.contains(listIndex) {
            guard currentTrackID == trackID else { return false }
            if listedOrder {
                return queueIDs.indices.contains(currentIndex)
                    && listIndex == currentIndex
            }
            // Shuffled: the current index walks the shuffled order,
            // so compare occurrence ordinals -- the nth copy in the
            // list lights only when the nth copy is the one playing.
            let shuffled = shuffledQueueIDs
            if shuffled.count == queueIDs.count,
               shuffled.indices.contains(currentIndex),
               shuffled[currentIndex] == trackID,
               shuffled.sorted() == queueIDs.sorted() {
                let rowOccurrence = listTrackIDs[...listIndex]
                    .filter { $0 == trackID }.count
                let playingOccurrence = shuffled[...currentIndex]
                    .filter { $0 == trackID }.count
                return rowOccurrence == playingOccurrence
            }
        }
        return currentTrackID == trackID
    }
}

/// Whether one remembered advance actually went somewhere, for
/// the loops that replay counted extra swipes after a refill or
/// an offline scan. Judging by the current track's id alone
/// stopped the loop when the advance landed on a duplicate copy
/// of the same song (the remaining swipes were dropped, or left
/// counted for a later advance to replay unasked), and when the
/// advance was remembered by another refill instead of starting
/// a song. A consumed advance changes the resolve generation,
/// the playhead, the current song, or a remembered-advance
/// count; a toast-only no-op changes none of them.
enum RememberedAdvancePlan {
    struct Snapshot: Equatable {
        var generation: Int
        var currentIndex: Int
        var currentTrackID: Int?
        var pendingCounts: [Int]
    }

    static func advanceWasConsumed(before: Snapshot, after: Snapshot) -> Bool {
        before != after
    }
}

/// The playback rate published to the lock screen / Control
/// Center. The system extrapolates elapsed time from this rate,
/// so claiming 1.0 while the song is still resolving or
/// buffering ran the lock-screen progress ahead of the audio
/// (then snapped it back when sound started). Only a song that
/// is actually sounding may claim a nonzero rate; the clock
/// sampler republishes the real rate once it is.
enum NowPlayingRatePlan {
    static func effective(requested: Double, isPlaying: Bool,
                          showsPlaybackLoading: Bool) -> Double {
        guard isPlaying, !showsPlaybackLoading,
              requested.isFinite, requested > 0 else { return 0 }
        return min(requested, 4)
    }
}
