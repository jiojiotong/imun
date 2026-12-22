#if os(iOS) || os(tvOS)
import Combine
import AVFoundation
import Foundation
import UIKit

enum RepeatMode: String, CaseIterable {
    case off, all, one

    var next: RepeatMode {
        switch self {
        case .off: return .all
        case .all: return .one
        case .one: return .off
        }
    }
}

/// The transport row's single loop button. Derived from the two underlying
/// switches (repeatMode + shuffleEnabled) so the "…" menu, CarPlay and
/// lock-screen commands — which still read those two switches — stay in
/// sync with the button. `.off` is reported truthfully (repeat off, no
/// shuffle — e.g. inside FM or after the menu turned repeat off) instead
/// of masquerading as sequential loop.
enum LoopMode {
    case off, one, shuffle, all

    var icon: String {
        switch self {
        case .off: return "repeat"
        case .one: return "repeat.1"
        case .shuffle: return "shuffle"
        case .all: return "repeat"
        }
    }

    var title: String {
        switch self {
        case .off: return "顺序播放"
        case .one: return "单曲循环"
        case .shuffle: return "随机循环"
        case .all: return "顺序循环"
        }
    }
}

/// Where playback started from — listed under "Recently Played" in the Dock
/// menu, where picking one reloads it and starts playing again.
///
/// This is deliberately separate from `PlaySource`: heartbeat mode plays out
/// of the liked-songs playlist for scrobbling purposes, but as a *place* it is
/// its own thing, and the recents page has no source at all.
struct PlayContext: Codable, Hashable {
    enum Kind: String, Codable {
        /// Reloaded by id.
        case playlist, album, artist
        /// Fixed per-account entry points, each reloaded from its own API.
        case daily, cloud, recents, heartbeat, fm
    }

    let kind: Kind
    /// Zero for the fixed entry points, which have no id of their own.
    let id: Int
    let name: String

    static func playlist(id: Int, name: String) -> PlayContext {
        .init(kind: .playlist, id: id, name: name)
    }

    static func album(id: Int, name: String) -> PlayContext {
        .init(kind: .album, id: id, name: name)
    }

    static func artist(id: Int, name: String) -> PlayContext {
        .init(kind: .artist, id: id, name: name)
    }

    static var daily: PlayContext { .init(kind: .daily, id: 0, name: String(localized: "每日推荐")) }
    static var cloud: PlayContext { .init(kind: .cloud, id: 0, name: String(localized: "音乐云盘")) }
    static var recents: PlayContext { .init(kind: .recents, id: 0, name: String(localized: "最近播放")) }
    static var heartbeat: PlayContext { .init(kind: .heartbeat, id: 0, name: String(localized: "心动模式")) }
    static var fm: PlayContext { .init(kind: .fm, id: 0, name: String(localized: "私人漫游")) }

    /// Identity is the place, not its current title — a renamed playlist is
    /// still the same entry in the recents list.
    static func == (lhs: PlayContext, rhs: PlayContext) -> Bool {
        lhs.kind == rhs.kind && lhs.id == rhs.id
    }

    func hash(into hasher: inout Hasher) {
        hasher.combine(kind)
        hasher.combine(id)
    }
}

enum RightPanel {
    case lyrics, queue
}

/// The playback engine: queue, shuffle/repeat, personal FM, URL resolution,
/// lyrics and playback history, backed by the iOS streaming deck.
/// High-frequency playback position, isolated so per-tick updates only
/// re-render the scrubbers/lyrics that observe it — not every view holding
/// the PlayerService.
@MainActor
final class PlaybackClock: ObservableObject {
    @Published var progress: TimeInterval = 0
}

@MainActor
final class PlayerService: ObservableObject {
    static let shared = PlayerService()

    // MARK: - Observable state

    @Published private(set) var queue: [Track] = []
    @Published private(set) var shuffledQueue: [Track] = []
    @Published private(set) var playNextList: [Track] = []
    @Published private(set) var currentIndex = -1
    /// Identity of the current queue as a whole. Rotated only when
    /// the queue is replaced (a new play, FM, a restored/reset
    /// session), never by edits inside it (play-next inserts,
    /// removals, reorders, shuffle toggles, tail appends). A mode
    /// continuation watcher keys ownership on this instead of
    /// guessing from track membership: a foreign queue built from
    /// a subset of the mode's songs used to be mistaken for the
    /// mode queue, while a play-next insert playing over it used
    /// to kill the refill for good.
    @Published private(set) var queueSessionID = UUID()
    /// The queue session an endless listening mode is refilling
    /// (see `ImunModeContinuation`), so the swipe-up page stays
    /// alive at the tail like FM and the Qishui feed. Without
    /// it the mode queue's tail disabled the gesture outright:
    /// no preview, no slide, no toast, the same song playing on
    /// while the refill was still in flight -- and the swipe
    /// never reached `next()`, so the drained-awaiting-append
    /// resume was never armed either. Keyed by session so a
    /// replaced queue stops expecting appends at once.
    private var queueAppendExpectedSessionID: UUID?

    func setQueueAppendExpected(sessionID: UUID?) {
        queueAppendExpectedSessionID = sessionID
    }

    var queueAppendExpected: Bool {
        queueAppendExpectedSessionID != nil
            && queueAppendExpectedSessionID == queueSessionID
    }
    /// Playback reached the queue tail and wanted a next song
    /// that was not there yet (EOF / failure skip / manual next
    /// at the end). A tail append landing while this is set
    /// resumes into the appended songs instead of leaving the
    /// player stopped at the old end. Cleared by pause, seek,
    /// replay and every new track start, so a listener who
    /// chose to stop is never auto-resumed.
    private(set) var queueDrainedAwaitingAppend = false {
        didSet { if !queueDrainedAwaitingAppend { queueDrainedManualAdvance = false; queueDrainedAdvanceCount = 0 } }
    }
    /// The drained wait came from a manual next/swipe: the
    /// append must advance even under repeat-one, with a
    /// play-next insert queued, or while the tail song is
    /// still resolving -- all of which blocked the resume
    /// and left the swipe on the same song.
    private var queueDrainedManualAdvance = false
    /// Manual swipes remembered while drained (Bool swallowed
    /// all but the first).
    private var queueDrainedAdvanceCount = 0
    @Published private(set) var currentTrack: Track? {
        didSet {
            guard currentTrack?.id != oldValue?.id else { return }
            // Clamp on restore too: a value persisted by an older
            // unbounded build must not resurrect an offset no line
            // can ever highlight under.
            lyricsTimingSteps = currentTrack.map {
                min(max(UserDefaults.standard.integer(forKey: "lyrics.timing.\($0.id)"), -100), 100)
            } ?? 0
        }
    }
    /// Positive values display lyrics earlier; integer tenths avoid rounding drift.
    @Published private(set) var lyricsTimingSteps = 0 {
        didSet {
            updateLyricsCursor(at: livePlaybackTime)
            lyricsCursor.seekRevision &+= 1
        }
    }
    var lyricsTimeOffset: TimeInterval { Double(lyricsTimingSteps) / 10 }

    func adjustLyricsTiming(by steps: Int) {
        setLyricsTiming(steps: lyricsTimingSteps + steps)
    }

    func setLyricsTiming(steps: Int) {
        guard let track = currentTrack else { return }
        // ±10s is already far past any authored offset; unbounded steps
        // persisted a cursor that could never highlight a line again.
        let steps = min(max(steps, -100), 100)
        lyricsTimingSteps = steps
        scheduleLyricsResync()
        let key = "lyrics.timing.\(track.id)"
        if steps == 0 { UserDefaults.standard.removeObject(forKey: key) }
        else { UserDefaults.standard.set(steps, forKey: key) }
    }
    private var playbackAccountID: Int?
    /// Queue snapshot taken by `resetForMusicAccountChange`, restored
    /// by `activateAccount` when the account that lands is the same
    /// one that left — re-login must not lose the queue. A different
    /// account (or guest) discards it.
    private var accountResetSnapshot: (session: PlaybackSession, recents: [PlayContext], scopes: Set<String>)?
    @Published private(set) var source: PlaySource = .none
    private let qishuiContinuation = QishuiQueueContinuation()
    private var qishuiFeedDrained = false
    @Published private var isLoadingQishuiFeed = false
    /// The in-flight Qishui load is a background continuation refill:
    /// seek/pause/track changes must not cancel it, and a user "next"
    /// that arrives while it runs is remembered, not swallowed.
    private var qishuiBackgroundLoad = false
    /// Advances remembered while a Qishui refill loads, counted:
    /// a bool coalesced fast repeated swipes (each swipe queues in
    /// the pager and calls next()) into a single advance, so three
    /// swipes at the tail skipped one song instead of three.
    private var pendingAdvanceCount = 0
    private var pendingUserAdvance: Bool { pendingAdvanceCount > 0 }
    /// A foreground advance deferred by the refill backoff: the
    /// retry load itself owes that one advance (extras during the
    /// wait count in `pendingAdvanceCount`), and its failure must
    /// retry once instead of settling terminally.
    private var qishuiAdvanceOwedByLoad = false
    /// Whether the remembered advance was the listener's "next" or an
    /// automatic one (EOF / failure skip) that landed during the refill:
    /// both must land when the batch does, but only the former may
    /// toast at the end of the queue or count as a manual start.
    private var pendingAdvanceUserInitiated = false
    /// Invalidates a scheduled post-backoff Qishui retry when the
    /// listener meanwhile seeks, pauses or changes track: the retry
    /// must not pause/advance a song they chose after it was armed.
    private var qishuiAdvanceRetryID = UUID()
    private var qishuiRefillFailures = 0
    private var qishuiRefillNotBefore = Date.distantPast
    /// Identity of the in-flight `loadMoreQishui` load. Its
    /// completion used to run unguarded: a refill landing after
    /// the listener had already skipped into a new song could
    /// append to a queue it no longer belonged to, toast over
    /// it, and -- with the new song still resolving and the
    /// engine itemless -- flip `isPlaying` false, so the song
    /// installed paused at 0:00.
    private var qishuiFeedLoadID: UUID?
    /// FM top-up fetch in flight (the post-advance refill), plus a
    /// next/trash that arrived while it runs.
    private var fmRefillInFlight = false
    /// Extra FM advances remembered while a refill loads, counted
    /// for the same reason as `pendingAdvanceCount`: a bool turned
    /// three fast swipes into two advances.
    private var fmAdvancePendingCount = 0
    private var fmAdvancePendingRefill: Bool { fmAdvancePendingCount > 0 }
    /// Manual intent (next/trash) that arrived while an FM refill
    /// was loading: it belongs to the advance the load is already
    /// performing, or to the remembered extra advance, and must
    /// reach that start as `userInitiated` so it bypasses the
    /// failure memory and clears the failure streak like any
    /// other manual start.
    private var fmAdvancePendingUserInitiated = false
    @Published private(set) var pendingQishuiScene: QishuiListeningScene?
    @Published private var fmLoadID: UUID?

    var showsPlaybackLoading: Bool {
        // A background continuation refill runs alongside the
        // playing song; it is not the song loading.
        (isLoadingQishuiFeed && !qishuiBackgroundLoad) || fmLoadID != nil
            || (isPlaying && (trackResolution?.generation == resolveGeneration || isBuffering))
    }
    @Published private var trackResolution: (generation: Int, task: Task<Void, Never>)?
    @Published private(set) var isPlaying = false {
        didSet { updateLyricsCursor(at: livePlaybackTime); samplePlaybackReporting() }
    }
    @Published private(set) var isBuffering = false {
        didSet { updateLyricsCursor(at: livePlaybackTime); samplePlaybackReporting() }
    }
    @Published private(set) var duration: TimeInterval = 0
    typealias AudioQualityBadgeState = PlaybackState.AudioQualityBadge
    /// Keep the last resolved badge while the next stream is being resolved.
    @Published private(set) var audioQualityBadgeState: AudioQualityBadgeState?
    @Published private(set) var servedQishuiQualityOption: AudioQualityOption?
    @Published private(set) var servedQuality: String? {
        didSet {
            // A third-party stream keeps its "external source" badge; the
            // badge reads the served tier alongside it.
            if let servedQuality, !servedQuality.isEmpty, unblockSource == nil {
                audioQualityBadgeState = .quality(servedQuality)
            }
        }
    }
    @Published private(set) var isSwitchingAudioQuality = false
    private var isReplacingQualityStream = false
    /// The quality title of the third-party stream, with its bitrate.
    @Published private(set) var externalQualityTitle: String?
    /// Bits per second the third-party source reported, kept with its cached copy.
    private var externalBitrate: Int?
    @Published private(set) var unblockSource: String? {
        didSet {
            if unblockSource == nil { externalQualityTitle = nil; externalBitrate = nil }
            if unblockSource != nil {
                audioQualityBadgeState = .externalSource
            } else if oldValue != nil, let servedQuality, !servedQuality.isEmpty {
                audioQualityBadgeState = .quality(servedQuality)
            }
        }
    }
    @Published private(set) var isTrial = false
    let clock = PlaybackClock()
    let lyricsCursor = LyricsCursor()
    let sleepTimer = SleepTimer()
    /// Passthrough to the clock so existing `progress` reads/writes keep working.
    var progress: TimeInterval {
        get { clock.progress }
        set { clock.progress = newValue }
    }
    @Published var repeatMode: RepeatMode = .off {
        didSet { UserDefaults.standard.set(repeatMode.rawValue, forKey: "player.repeat") }
    }

    @Published private(set) var shuffleEnabled = false {
        didSet { UserDefaults.standard.set(shuffleEnabled, forKey: "player.shuffle") }
    }
    @Published var volume: Float = 1 {
        didSet {
            let sanitized = volume.isFinite ? min(max(volume, 0), 1) : 0.8
            if sanitized != volume { volume = sanitized; return }
            engine.volume = volume
            UserDefaults.standard.set(volume, forKey: "player.volume")
        }
    }

    @Published private(set) var isFMMode = false
    /// Repeat/shuffle as they were before FM forced them off; restored
    /// when FM is left, so a漫游 session does not silently erase the
    /// listener's standing loop preference.
    private var preFMLoopPreference: (repeatMode: RepeatMode, shuffle: Bool)?
    /// Where playback was before a play-next insert took over, newest
    /// last. `previous()` walks this before the queue index, so going
    /// back after an inserted song returns to the song it interrupted
    /// instead of the queue neighbour of the insert.
    /// `forTrackID` is the inserted song whose playback this entry
    /// belongs to: once playback moves on by any other route the
    /// entry is stale and `previous()` must not jump back through it.
    private var playNextHistory: [(track: Track, queueIndex: Int, forTrackID: Int)] = []
    /// Seed for the next shuffle cycle at the repeat-all tail.
    /// The swipe preview and the advance both derive the cycle
    /// from it, so they agree on the song; it advances once a
    /// cycle is consumed, so each lap is a new order.
    private var shuffleCycleSeed = UInt64.random(in: 0..<UInt64.max)
    private var shuffleCycleCount: UInt64 = 0
    private var nextShuffleCycleSeed: UInt64 {
        shuffleCycleSeed &+ shuffleCycleCount &* 0x9E37_79B9_7F4A_7C15
    }

    private func enterFMPreferences() {
        guard !isFMMode else { return }
        preFMLoopPreference = (repeatMode, shuffleEnabled)
        // Persisted too: FM forces both switches off (their didSets
        // overwrite the standing preference), so a kill inside FM
        // restored the FM session with the preference only in the
        // dead process's memory and leaving FM lost it for good.
        UserDefaults.standard.set(repeatMode.rawValue, forKey: "player.preFM.repeat")
        UserDefaults.standard.set(shuffleEnabled, forKey: "player.preFM.shuffle")
    }

    private func leaveFMPreferences() {
        guard isFMMode else { return }
        isFMMode = false
        if let saved = preFMLoopPreference {
            repeatMode = saved.repeatMode
            shuffleEnabled = saved.shuffle
            preFMLoopPreference = nil
        }
        UserDefaults.standard.removeObject(forKey: "player.preFM.repeat")
        UserDefaults.standard.removeObject(forKey: "player.preFM.shuffle")
    }

    private func recordPlayNextHistory(for inserted: Track) {
        guard let currentTrack else { return }
        playNextHistory.append((currentTrack, currentIndex, inserted.id))
        if playNextHistory.count > 50 { playNextHistory.removeFirst(playNextHistory.count - 50) }
    }
    /// The QQ listening mode FM is playing; nil is the regular FM feed.
    @Published private(set) var qqFMSceneID: String?
    @Published private(set) var fmUpcoming: [Track] = []
    /// Where playback was most recently started from, newest first —
    /// surfaced as "Recently Played" in the Dock menu.
    @Published private(set) var recentContexts: [PlayContext] = []
    @Published private(set) var lyrics: ParsedLyrics? {
        didSet {
            updateLyricsCursor(at: livePlaybackTime)
        }
    }
    private var lyricsSettingsObservation: AnyCancellable?
    @Published private(set) var lyricsLoadFailed = false
    @Published private(set) var lyricsSource: LyricsSource = .automatic
    @Published private(set) var resolvedLyricsSource: LyricsSource?
    @Published private(set) var lyricsSourceLoading = false
    private var lyricsRequestID = UUID()
    private var lyricsSourceSelectionID = 0
    @Published var activePanel: RightPanel?
    @Published var showNowPlaying = false

    /// The list the player is walking through (shuffled or ordered).
    var activeQueue: [Track] { shuffleEnabled ? shuffledQueue : queue }

    /// Derived from `nextCandidates()` — the same list advance, offline
    /// scan and prefetch walk — so the panel shows FM's upcoming songs
    /// and the repeat-all wrap-around instead of a second, divergent
    /// derivation that hid both. Capped at 200 rows for display.
    var upcomingTracks: [Track] {
        Array(nextCandidates().prefix(200).map(\.track))
    }

    /// True upcoming count; `upcomingTracks` is capped at 200 rows for
    /// display, so headers must not count it directly.
    var upcomingTrackCount: Int { nextCandidates().count }

    /// Current + upcoming for the queue header, without counting
    /// the repeat-all wrap copy of the current song twice.
    var queueDisplayTotal: Int {
        let includesCurrentCopy = !isFMMode && repeatMode == .all
            && source.qishuiFeed == nil
            && activeQueue.indices.contains(currentIndex)
            && activeQueue[currentIndex].id == currentTrack?.id
        return PlaybackQueuePlan.displayTotal(
            upcomingCount: upcomingTrackCount,
            hasCurrent: hasCurrentTrack,
            upcomingIncludesCurrentCopy: includesCurrentCopy)
    }

    /// The song a user-initiated "next" would start, when it can be known
    /// locally. Drives the interactive swipe-up page preview.
    var upNextTrackPreview: Track? {
        if usesOfflineQueue {
            // Offline advance skips to the first song on the device;
            // previewing the raw head showed a song that then did
            // not start. Cached copies are not synchronously known,
            // so a cache-only landing shows the loading page. The
            // repeat-all wrap copy of the current song is not a
            // next song for a manual swipe (see
            // `PlaybackQueuePlan.offlineCandidates`), so it is
            // never previewed as one either.
            return PlaybackQueuePlan.offlineCandidates(
                nextCandidates(), currentIndex: currentIndex,
                currentID: currentTrack?.id, userInitiated: true,
                excludingFailedCurrent: false).first {
                DownloadManager.shared.isDownloaded(trackID: $0.track.id)
            }?.track
        }
        if isFMMode { return fmUpcoming.first }
        if let first = playNextList.first { return first }
        let list = activeQueue
        guard !list.isEmpty else { return nil }
        // No playhead yet (restored queue, shuffle toggled before
        // anything played): next() starts the head of the queue,
        // so the swipe page previews it instead of refusing.
        if currentIndex < 0 { return list.first }
        let next = currentIndex + 1
        if next < list.count { return list[next] }
        // Endless feed at the tail: the next song is the refill
        // still in flight, not the repeat-all wrap to the head
        // (advance no longer wraps while appends are expected),
        // so preview nothing and let the loading page show.
        if repeatMode == .all, source.qishuiFeed == nil,
           !queueAppendExpected {
            // At the shuffle tail the advance starts a re-shuffled
            // cycle, not the head of the old order: preview the
            // deterministic cycle's head, which is the song the
            // swipe will actually land on.
            if shuffleEnabled, list.count > 1,
               currentIndex == list.count - 1 {
                return PlaybackQueuePlan.reshuffledCycle(
                    shuffledQueue, avoidingFirstID: currentTrack?.id,
                    seed: nextShuffleCycleSeed).first
            }
            // One-song repeat-all wraps onto itself; next()
            // refuses that, so do not preview it as a next page.
            return list.count > 1 ? list.first : nil
        }
        return nil
    }

    /// Whether a user-initiated "next" has somewhere to go even when the
    /// exact track needs a network fetch first: a Qishui recommendation
    /// continuation page or a Personal FM refill.
    var hasUpNextPage: Bool {
        // A known next song from another platform cannot start:
        // next() only toasts, so the swipe must not slide a full
        // preview page out and bounce back to the same song.
        if let preview = upNextTrackPreview { return canStartPlaying(preview) }
        if usesOfflineQueue, !nextCandidates().isEmpty { return true }
        if isFMMode { return true }
        if let feed = source.qishuiFeed, feed.hasMore || feed.isScene { return true }
        // An endless mode queue at its tail: the refill is in
        // flight, so the swipe slides the loading page and arms
        // the drained-awaiting-append resume instead of dying
        // silently on the same song.
        if queueAppendExpected, currentTrack != nil { return true }
        return false
    }

    var hasCurrentTrack: Bool { currentTrack != nil }

    /// State one advance must change to count as consumed (see
    /// `RememberedAdvancePlan`): a duplicate copy starting, or
    /// the advance being remembered by another refill, both
    /// leave the current track's id unchanged.
    private var rememberedAdvanceSnapshot: RememberedAdvancePlan.Snapshot {
        .init(generation: resolveGeneration, currentIndex: currentIndex,
              currentTrackID: currentTrack?.id,
              pendingCounts: [pendingAdvanceCount, offlineAdvancePendingCount,
                              fmAdvancePendingCount])
    }

    // MARK: - Engine

    private let engine = AudioPlaybackDeck()
    private var lastPlaybackCheckpoint = ContinuousClock.now

    /// Live playback position straight from the player, for smooth per-frame
    /// karaoke highlighting (the published `progress` is intentionally coarse).
    var livePlaybackTime: TimeInterval {
        if let pendingSeek, engine.itemID == pendingSeek.itemID { return pendingSeek.target }
        return engine.currentPlaybackTime ?? progress
    }
    private var pendingSeek: (target: TimeInterval, itemID: UUID)?
    private var seekTargetDuringLoad: (generation: Int, target: TimeInterval)?
    private var seekCompletion: (@MainActor () -> Void)?
    private var clockSampling: Task<Void, Never>?
    private var lyricsResync: Task<Void, Never>?
    private var streamCache: StreamingAudioCacheWriter?
    private var audioCacheLease: UUID?
    private var engineInstallationID = UUID()
    private var resolveGeneration = 0
    /// The generation whose song the listener asked to hear playing.
    /// `isPlaying` alone cannot carry that intent across the
    /// resolve/install window: asynchronous callbacks that have
    /// nothing to do with this song (a Qishui refill landing at the
    /// tail, an interruption) can flip it false while the song is
    /// still loading, and the install then sampled the flipped
    /// value and loaded the song paused at 0:00 with nobody left
    /// to press play. A real pause cancels the resolution and
    /// bumps the generation, so a still-current generation with
    /// this intent set must autoplay; `pause()` and terminal
    /// stops clear it.
    private var playbackIntentGeneration: Int?
    /// A loaded item sitting paused while playback intent is on:
    /// which install, how much stall time the sampler has
    /// credited (see `PlaybackWatchdogPlan`), when it last
    /// sampled, and whether the one nudge (`engine.play()`) was
    /// already spent. The buffering watchdog never sees this
    /// state (it requires `.loading`), so without this the song
    /// froze at 0:00 forever.
    private var pausedIntentStall: (installationID: UUID, elapsed: TimeInterval, lastSampleAt: Date, nudged: Bool)?
    /// A deck reporting `.playing` with a frozen clock (see
    /// `PlaybackFrozenClockPlan`), timed by credited sampler
    /// time like the other watchdogs: wall-clock timing either
    /// never accumulated across lock-screen sampling gaps or
    /// spent the whole timeout on the first sample after wake.
    private var frozenClockStall: (installationID: UUID, position: TimeInterval, elapsed: TimeInterval, lastSampleAt: Date, nudged: Bool)?
    /// A seek issued while paused whose target never arrives:
    /// the buffering watchdog requires playing intent, so a
    /// paused seek into a dead region spun forever with
    /// `pendingSeek` blocking the clock sampler. Credited-time
    /// episode for that seek, keyed by its engine item.
    private var pausedSeekStall: (itemID: UUID, elapsed: TimeInterval, lastSampleAt: Date)?
    private var lyricsLoad: (trackID: Int, generation: Int, requestID: UUID, task: Task<Bool, Never>)?
    private var consecutiveFailures = 0
    /// Actually-sounded seconds of the current song; ends the
    /// failure streak (see `PlayedSecondsTracker`).
    private var playedSeconds = PlayedSecondsTracker()
    /// The buffering episode the stall watchdog is timing: which
    /// install, the frozen position, and how much stall time the
    /// sampler has credited. Reset by recovery, position
    /// progress, pause and interruption, so only one
    /// uninterrupted no-progress stretch can fail a stream
    /// (see `PlaybackStallPlan`).
    private var bufferingStall: (installationID: UUID, position: TimeInterval, elapsed: TimeInterval, lastSampleAt: Date)?
    /// Whether this song start already spent its one local-copy
    /// recovery after a mid-play failure, so a cache/download that
    /// loads but dies at the same point cannot loop recovery
    /// forever (connectivity recovery bumps the generation, so a
    /// generation key would not bound it).
    private var localRecoverySpent = false
    private var attemptedUnblockSources: Set<AudioSourceID> = []
    /// The resolve generation that already spent its one custom-source
    /// re-admission after an engine failure (see
    /// `handleUnblockItemFailure`), so a second failure gives up instead
    /// of looping. Same idiom as `itemRetryGeneration`.
    private var customUnblockRetryGeneration: Int?
    @Published private(set) var currentUnblockSourceID: AudioSourceID?
    /// The resolve generation that already spent its one reload after a
    /// failed item, so a reload that fails too gives up instead of looping.
    private var itemRetryGeneration: Int?
    /// Guards the EOF delegate and the background clock fallback from advancing
    /// the same item twice.
    private var endedItemID: UUID?
    /// Watchdog for an EOF delegate that never reached the main actor: the
    /// clock must stay parked near the end of the track for a short moment.
    private var endOfTrackClock: (seconds: TimeInterval, since: Date)?
    /// Keeps background playback alive long enough to resolve and start the
    /// next queue item after natural EOF on the lock screen.
    #if os(iOS)
    private var autoAdvanceBackgroundTask: UIBackgroundTaskIdentifier = .invalid
    #endif
    /// Set when a failure skips to the next song, so that skip keeps counting
    /// toward the stop after five in a row instead of resetting it.
    private var advancingAfterFailure = false
    /// Why the last resolved address could not play (engine load
    /// failure / spoken-notice rejection), for the failure toast:
    /// the resolve itself succeeded, so no resolve reason was
    /// recorded and the toast used to name no cause at all.
    private var lastStreamFailureReason: String?
    /// The failure being skipped, so an advance that immediately
    /// runs out of queue can still name it instead of replacing
    /// its toast with a causeless 没有下一首.
    private var lastFailureMessage: String?
    private var scrobbled = false
    private var reportingBitrate: Int?
    private let historyReporter = PlaybackHistoryReporter()
    private let kugouReporter = KugouPlaybackReporter()
    private let cloudHistoryReporter = CloudHistoryReporter()
    private var historySession: PlaybackHistoryReporter.Session?

    // MARK: - Offline playback (downloads)

    /// The song that could not play because it is not on this device.
    @Published var offlineIssue: OfflinePlaybackIssue?
    /// Held while the player item reads a downloaded file, so the download
    /// cannot be deleted from under it.
    private var offlinePlaybackLease: OfflinePlaybackLease?
    private var offlineScan: Task<Void, Never>?
    private var offlineScanID = UUID()
    /// The scan a seek may cancel: an offline-previous scan runs
    /// while the current song keeps sounding, so seeking (choosing
    /// this song again) voids it. A forward scan has already
    /// stopped the engine and must not be cancelled by a seek.
    private var offlinePreviousScanID: UUID?
    /// Extra previous presses remembered while a previous-scan
    /// runs: restarting the scan per press recomputed from the
    /// same index and two fast presses went back one song.
    private var offlinePreviousPendingCount = 0
    /// Extra advances remembered while an offline scan runs,
    /// counted like the FM/Qishui refills: restarting the scan
    /// per swipe recomputed candidates from the same index and
    /// coalesced fast swipes into one advance.
    private var offlineAdvancePendingCount = 0
    private var networkState = DownloadNetworkState.unknown
    private var networkObservation: AnyCancellable?
    private var offlineActivatedScope: String?
    /// Set by an automatic advance and consumed by `startPlaying`: a song that
    /// turns out to be missing offline is skipped rather than reported.
    private var pendingAutoAdvance = false
    private var currentWasAdvanced = false

    // MARK: - Queue prefetch (song cache)

    /// Fills the cache with the next few songs while the network is free.
    private let queuePrefetcher = QueuePrefetcher()
    private var prefetchObservations: Set<AnyCancellable> = []
    private var prefetchUpdateScheduled = false
    private var sourceWarmTask: Task<Void, Never>?
    /// The last next-tracks warm-up attempt (current track, the next
    /// two track IDs, when, and whether the server accepted it).
    /// This state keeps repeat checks from re-prefetching, while
    /// still letting a failed attempt retry after a cooldown and a
    /// long pause re-warm before the cached addresses expire.
    private var warmAttempt: (currentID: Int, nextIDs: [Int], quality: String, at: Date, succeeded: Bool)?
    /// Playlist-open preheat (first six tracks, head priority):
    /// its own attempt signature so browsing never disturbs the
    /// next-track warm-up above.
    private var headWarmTask: Task<Void, Never>?
    private var headWarmAttempt: (ids: [Int], quality: String, at: Date, succeeded: Bool)?
    /// Latest playlist head asked for while a warm was in flight.
    private var pendingHeadWarmTracks: [Track]?
    /// The queue cache-fill window opens once per current track;
    /// the warm-up check above is the one that may repeat.
    private var queuePrefetchWindowTrackID: Int?
    /// The staged opening's first stage (next song alone) also
    /// opens once per current track, a few seconds before the
    /// full window above.
    private var queuePrefetchNextTrackID: Int?
    /// Local fill for a playlist / mode queue that has just
    /// appeared but is not playing yet: its first songs land on
    /// the phone ahead of the tap (see `warmPlaylistHead`). Its
    /// own worker so browsing never disturbs the playing queue's
    /// window; it only runs while nothing is playing, so the two
    /// never split the link.
    private let headPrefetcher = QueuePrefetcher()

    private enum ResolvedURLLoadResult {
        case loaded
        case superseded
        /// The address resolved, but the asset itself is not the song:
        /// a few seconds of spoken copyright notice for a track that
        /// should be minutes long. Nothing was played.
        case rejected
        /// The engine could not load the asset (error, EOF before
        /// start, or the deck's load timeout). Reported here only —
        /// the deck does not also fire its failure delegate for a
        /// load that never settled, so exactly one path handles it.
        case failed
    }

    private init() {
        sleepTimer.onDeadlineReached = { [weak self] in
            // A terminal pause, like the listener's own: a failure
            // skip it interrupted must not make the next manual
            // start inherit the streak.
            self?.advancingAfterFailure = false
            self?.pause()
        }
        // The iPad uses the system volume control; avoid a second persisted
        // gain underneath it. Other layouts retain their in-app volume control.
        let restoredVolume = UserDefaults.standard.object(forKey: "player.volume") as? Float ?? 0.8
        volume = UIDevice.current.userInterfaceIdiom == .pad
            ? 1 : (restoredVolume.isFinite ? min(max(restoredVolume, 0), 1) : 0.8)
        engine.volume = volume
        repeatMode = UserDefaults.standard.string(forKey: "player.repeat")
            .flatMap(RepeatMode.init) ?? .off
        // Like repeatMode, shuffle is a standing preference: toggling it
        // before anything plays (no session to persist) must survive a
        // relaunch. A restored session overrides this in applyPlaybackSession.
        shuffleEnabled = UserDefaults.standard.bool(forKey: "player.shuffle")

        #if os(iOS) || os(tvOS)
        do {
            // Category only: activating here interrupted whatever
            // else was playing the moment the app opened, before
            // the listener pressed play. The deck activates the
            // session when playback actually starts.
            try AVAudioSession.sharedInstance().setCategory(.playback, mode: .default, policy: .longFormAudio, options: [])
        } catch {
            print("Failed to activate audio session: \(error)")
        }

        // Resume after interruptions (phone calls, WeChat voice messages, …).
        NotificationCenter.default.addObserver(
            forName: AVAudioSession.interruptionNotification,
            object: AVAudioSession.sharedInstance(), queue: .main
        ) { [weak self] note in
            MainActor.assumeIsolated {
                self?.handleAudioInterruption(note)
            }
        }
        // Pause when the output route disappears (headphones unplugged).
        NotificationCenter.default.addObserver(forName: UIApplication.willTerminateNotification, object: nil, queue: .main) { [weak self] _ in
            MainActor.assumeIsolated {
                guard let self else { return }
                self.kugouReporter.finish(position: self.engine.currentPlaybackTime ?? self.progress, completed: false)
                PlaybackStateStorage.flush()
            }
        }
        NotificationCenter.default.addObserver(
            forName: AVAudioSession.routeChangeNotification,
            object: AVAudioSession.sharedInstance(), queue: .main
        ) { [weak self] note in
            MainActor.assumeIsolated {
                guard let self,
                      let reasonValue = note.userInfo?[AVAudioSessionRouteChangeReasonKey] as? UInt,
                      let reason = AVAudioSession.RouteChangeReason(rawValue: reasonValue),
                      reason == .oldDeviceUnavailable else { return }
                // The old device is gone but the route landed on
                // another private output (wired unplugged while
                // AirPods are connected): playback continuing
                // there is not blasting the speaker, so do not
                // pause for it.
                let outputs = AVAudioSession.sharedInstance().currentRoute.outputs
                if outputs.contains(where: {
                    $0.portType != .builtInSpeaker && $0.portType != .builtInReceiver
                }) { return }
                // Headphones gone mid-interruption: the recorded
                // resume intent must not blast the speaker after.
                if self.interruptionActive {
                    self.wasPlayingBeforeInterruption = false
                    return
                }
                guard self.isPlaying else { return }
                self.advancingAfterFailure = false
                self.pause()
            }
        }
        // Media services reset (mediaserverd restart): the session
        // category and every player item are invalidated. Without
        // this the player stayed "playing" over a dead item and
        // the play button toggled that corpse forever.
        NotificationCenter.default.addObserver(
            forName: AVAudioSession.mediaServicesWereResetNotification,
            object: AVAudioSession.sharedInstance(), queue: .main
        ) { [weak self] _ in
            MainActor.assumeIsolated {
                guard let self else { return }
                try? AVAudioSession.sharedInstance().setCategory(
                    .playback, mode: .default, policy: .longFormAudio, options: [])
                self.interruptionActive = false
                self.wasPlayingBeforeInterruption = false
                if self.engine.hasCurrentItem, self.livePlaybackTime.isFinite {
                    self.progress = max(0, self.livePlaybackTime)
                }
                self.advancingAfterFailure = false
                self.pause()
                // Drop the invalidated item so the next play press
                // re-resolves at the saved position instead of
                // resuming a dead deck.
                self.clearEngine()
                self.releaseCurrentPlaybackResources()
                NowPlayingManager.shared.updateElapsed(self.progress, rate: 0)
            }
        }
        #endif

        clockSampling = Task { @MainActor [weak self] in
            while !Task.isCancelled {
                // 30 Hz only while something can move: paused/idle
                // sampling re-ran the lyrics cursor, reporting and
                // warm-up checks forever for a static position. The
                // watchdogs and EOF fallback all require playing
                // (or a resolution on its way there), and the slow
                // tick still catches their state changes.
                let active = self.map {
                    $0.isPlaying || $0.isBuffering || $0.trackResolution != nil
                } ?? false
                try? await Task.sleep(for: .milliseconds(active ? 33 : 500))
                guard !Task.isCancelled else { return }
                self?.samplePlaybackClock()
            }
        }

        lyricsSettingsObservation = SettingsManager.shared.$verbatimLyrics
            .removeDuplicates().dropFirst().sink { [weak self] enabled in
                guard let self else { return }
                // This switch changes presentation and lead time, not
                // the authored source timeline. @Published delivers before
                // the setting is stored, so use its incoming value explicitly.
                self.updateLyricsCursor(at: self.livePlaybackTime, wordByWord: enabled)
                self.lyricsCursor.seekRevision &+= 1
            }

        NowPlayingManager.shared.attach(to: self)
        offlineActivatedScope = AccountStore.shared.offlineScope
        networkObservation = DownloadManager.shared.$network.removeDuplicates().sink { [weak self] network in
            self?.networkState = network
        }
        observePrefetchInputs()
        // Remove abandoned temporary transfers and trim legacy image variants
        // asynchronously; neither operation is gated by the song-cache toggle.
        Task.detached(priority: .utility) {
            _ = TemporaryFileCleaner.purgeStale()
            try? await ImageCache.shared.enforceDiskLimit()
            // Warm the offline index/recovery scan off the start path.
            try? await OfflineStore.shared.prepare()
        }
        // The cache keeps its default limit until something writes to it, and
        // trims to that on every release; a cache-only session must not lose
        // songs on the way.
        if SettingsManager.shared.enableAudioCache {
            // Temporary buffers older than a day are dropped on launch;
            // liked tracks are exempt (see AudioCache.protectedTrackIDs).
            // Same trigger as the size enforce below, no background timer.
            let protectedTrackIDs = ImunLikedTracks.shared.likedTrackIDs
            let automaticCache = SettingsManager.shared.audioCacheAutomatic
            Task {
                // One scan for oversized + expired + size enforce;
                // three queued scans used to block the first tap's
                // cache lookup behind all of them.
                try? await AudioCache.shared.launchMaintenance(
                    protectedTrackIDs: protectedTrackIDs,
                    automatic: automaticCache,
                    maximumSizeMB: await SettingsManager.shared.effectiveAudioCacheSizeMB())
            }
        }
        // Batch 14: the decrypted official-route files live outside
        // AudioCache and never expired on their own. This runs even when the
        // song cache is off: prepare() writes decrypted files regardless of
        // that setting, so gating the purge on it would let them pile up.
        Task { _ = QishuiAudio.purgeStale() }
        restoreState()
        // Restoring a paused session does not call startPlaying. Its lyrics
        // still need to load before the player is opened for the first time.
        Task { await loadCurrentLyricsIfNeeded() }
    }

    /// Set while the user drags the seek bar so the time observer doesn't fight the thumb.
    var isScrubbing = false

    #if os(iOS) || os(tvOS)
    private var wasPlayingBeforeInterruption = false
    private var interruptionActive = false

    private func handleAudioInterruption(_ note: Notification) {
        guard let typeValue = note.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt,
              let type = AVAudioSession.InterruptionType(rawValue: typeValue) else { return }
        switch type {
        case .began:
            // A repeated began must not overwrite the recorded
            // intent with the already-paused state.
            wasPlayingBeforeInterruption = interruptionActive
                ? (wasPlayingBeforeInterruption || isPlaying) : isPlaying
            interruptionActive = true
            if isPlaying {
                progress = livePlaybackTime
                // Freeze decoding too, so resume can restart the hardware after
                // the system releases our audio session.
                engine.pause()
                isPlaying = false
                NowPlayingManager.shared.updateElapsed(progress, rate: 0)
                persistState()
            }
        case .ended:
            let optionsValue = note.userInfo?[AVAudioSessionInterruptionOptionKey] as? UInt ?? 0
            let options = AVAudioSession.InterruptionOptions(rawValue: optionsValue)
            let shouldResume = wasPlayingBeforeInterruption && options.contains(.shouldResume)
            wasPlayingBeforeInterruption = false
            interruptionActive = false
            guard shouldResume else {
                // The system declined the resume: a song still
                // installing must land paused, not autoplay off
                // the intent recorded before the interruption.
                playbackIntentGeneration = nil
                return
            }
            // Record the resume intent before touching the deck: a
            // resume the deck refuses (audio session not yet back)
            // used to settle paused with intent cleared, invisible
            // to the paused-intent watchdog -- frozen at the
            // interruption point until the listener pressed play.
            playbackIntentGeneration = resolveGeneration
            engine.play()
            // Still resolving (no engine item yet): keep the playing
            // intent so the install autoplays when it lands, instead
            // of settling paused after the call. With an item, the
            // intent above arms the watchdog if the deck stayed
            // paused, so report playing like a fresh start does.
            isPlaying = engine.hasCurrentItem || trackResolution != nil
            NowPlayingManager.shared.updateElapsed(progress, rate: isPlaying ? 1 : 0)
        @unknown default:
            break
        }
    }
    #endif

    // MARK: - Entry points

    /// Registers queue metadata in the platform catalog. Only
    /// the starting track is needed before first sound (and
    /// `startPlaying` restores it); registering a several-
    /// thousand-song playlist synchronously on the tap path was
    /// main-thread dictionary work delaying the resolve task.
    /// Small queues keep the old synchronous behaviour; large
    /// ones restore the rest in chunks that yield the main
    /// actor between slices -- every later consumer (advance,
    /// quality menu, add-to-playlist) restores its own track
    /// on demand, so nothing waits on the tail.
    private func restoreQueueMetadata(_ tracks: [Track], startingAt startIndex: Int) {
        guard tracks.count > 64 else {
            tracks.forEach { PlatformMusicAPI.shared.restore($0) }
            return
        }
        if tracks.indices.contains(startIndex) {
            PlatformMusicAPI.shared.restore(tracks[startIndex])
        }
        let rest = tracks.enumerated()
            .filter { $0.offset != startIndex }
            .map(\.element)
        Task { @MainActor in
            var index = 0
            while index < rest.count {
                let end = min(index + 256, rest.count)
                for track in rest[index..<end] {
                    PlatformMusicAPI.shared.restore(track)
                }
                index = end
                await Task.yield()
            }
        }
    }

    /// - Parameter context: the place these tracks came from. Supplying it
    ///   lists that place in the Dock menu's recently played section; callers
    ///   playing an ad-hoc selection (search results, a single track) omit it.
    func play(tracks: [Track], source: PlaySource, startAt track: Track? = nil,
              startAtIndex: Int? = nil, context: PlayContext? = nil) {
        guard !tracks.isEmpty else { return }
        // A queue of source-only tracks (found through custom-source search)
        // mixes LX platforms and carries no platform account, so the
        // current-provider guard below does not apply: hand it straight to
        // `playSourcedTracks`. This is the path every search-row tap takes
        // (`TrackListView` always calls `play(tracks:source:)`), and the
        // path `playTrack` takes for a single track outside the queue.
        if tracks.allSatisfy({ $0.platformSong?.lxPlatform != nil }) {
            playSourcedTracks(tracks, startAt: track, startAtIndex: startAtIndex)
            return
        }
        let provider = MusicProviderContext.shared.current
        guard tracks.allSatisfy({ ($0.platformSong?.source.rawValue ?? "netease") == provider.rawValue }) else {
            ToastCenter.shared.show("请先切换到歌曲所属的音乐平台")
            return
        }
        if let context { recordRecent(context) }
        leaveFMPreferences()
        advancingAfterFailure = false
        playNextHistory.removeAll()
        queueSessionID = UUID()
        queue = tracks
        self.source = source
        playNextList.removeAll()
        let startTrack = track ?? tracks[0]
        // A repeated song starts at the occurrence the caller
        // named (row index when it has one), else the first copy.
        let startIndex = PlaybackQueuePlan.startIndex(
            tracks: tracks, startAt: track, startAtIndex: startAtIndex)
        if shuffleEnabled {
            reshuffle(keeping: tracks[startIndex], atQueueIndex: startIndex)
            currentIndex = 0
        } else {
            currentIndex = startIndex
        }
        startPlaying(activeQueue[currentIndex], userInitiated: true)
        restoreQueueMetadata(tracks, startingAt: startIndex)
        // Warm the next six in parallel with the first song's
        // resolve, not after it starts sounding.
        scheduleUpdatePrefetch()
        if let artist = startTrack.artists.first?.name {
            ImunListeningHistory.record(artists: [artist])
        }
        resetQishuiContinuation()
        // After the reset, which would otherwise cancel the refill
        // a short scene queue needs right away.
        prefetchQishuiContinuationIfNeeded()
    }

    /// Plays tracks found through custom-source search. The queue may mix
    /// LX platforms (wy/kw/mg/qs), so the current-provider guard in
    /// `play(tracks:source:)` does not apply; every track carries its
    /// platform ID and its audio resolves only through the unblock chain
    /// (see `startPlaying` / `resolveAndLoad`).
    func playSourcedTracks(_ tracks: [Track], startAt track: Track? = nil,
                           startAtIndex: Int? = nil) {
        guard !tracks.isEmpty else { return }
        leaveFMPreferences()
        advancingAfterFailure = false
        playNextHistory.removeAll()
        queueSessionID = UUID()
        queue = tracks
        self.source = .none
        playNextList.removeAll()
        let startIndex = PlaybackQueuePlan.startIndex(
            tracks: tracks, startAt: track, startAtIndex: startAtIndex)
        if shuffleEnabled {
            reshuffle(keeping: tracks[startIndex], atQueueIndex: startIndex)
            currentIndex = 0
        } else {
            currentIndex = startIndex
        }
        startPlaying(activeQueue[currentIndex], userInitiated: true)
        restoreQueueMetadata(tracks, startingAt: startIndex)
        scheduleUpdatePrefetch()
        resetQishuiContinuation()
        prefetchQishuiContinuationIfNeeded()
    }

    func playQishuiScene(_ scene: QishuiListeningScene) {
        guard MusicProviderContext.shared.current == .qishui, pendingQishuiScene != scene else { return }
        advancingAfterFailure = false
        // A background refill owns the continuation's single load slot;
        // `load` below would silently never call back and the scene
        // pick would stick in the loading state. The explicit scene
        // choice supersedes the refill.
        if qishuiBackgroundLoad {
            qishuiContinuation.cancel()
            qishuiFeedLoadID = nil
            qishuiBackgroundLoad = false
            isLoadingQishuiFeed = false
            pendingAdvanceCount = 0
            qishuiAdvanceOwedByLoad = false
        }
        pause()
        let outgoing = currentTrack
        let played = QishuiPlayedMedia(track: outgoing, position: progress)
        let state = QishuiMusicAPI.shared.feedState(.scene(scene))
        pendingQishuiScene = scene
        isLoadingQishuiFeed = true
        qishuiContinuation.load(state, excluding: [outgoing].compactMap { $0 },
                                played: [played].compactMap { $0 }) { [weak self] result in
            guard let self else { return }
            self.pendingQishuiScene = nil
            self.isLoadingQishuiFeed = false
            switch result {
            case .success(let batch):
                guard !batch.tracks.isEmpty else {
                    ToastCenter.shared.show(String(localized: "此场景暂无推荐歌曲"))
                    return
                }
                self.play(tracks: batch.tracks, source: .qishuiFeed(batch.state, playlistID: nil))
            case .failure(let error):
                ToastCenter.shared.show(error.localizedDescription)
            }
        }
    }

    /// Whether `startPlaying` would accept this track under the
    /// current provider. Manual jumps check first: they used to move
    /// `currentIndex` (or consume a play-next entry) and only then
    /// toast, leaving the index pointing at a song that never
    /// started while `currentTrack` stayed on the old one.
    private func canStartPlaying(_ track: Track) -> Bool {
        track.platformSong?.lxPlatform != nil
            || (track.platformSong?.source.rawValue ?? "netease") == MusicProviderContext.shared.current.rawValue
    }

    private func resetQishuiContinuation() {
        qishuiContinuation.reset()
        qishuiFeedLoadID = nil
        qishuiBackgroundLoad = false
        isLoadingQishuiFeed = false
        pendingAdvanceCount = 0
        qishuiAdvanceOwedByLoad = false
    }

    private func cancelQishuiFeedLoad() {
        // A background continuation refill survives seek/pause/track
        // changes: cancelling it left the tail empty and the next
        // advance waiting on a load that would never land. Only a
        // foreground load (scene pick, explicit tail advance) cancels.
        guard !qishuiBackgroundLoad else { return }
        qishuiContinuation.cancel()
        qishuiFeedLoadID = nil
        pendingQishuiScene = nil
        isLoadingQishuiFeed = false
        pendingAdvanceCount = 0
        qishuiAdvanceOwedByLoad = false
    }

    func playTrack(_ track: Track) {
        // A repeated song plays its upcoming occurrence, not a copy
        // already behind the playhead.
        if let candidate = nextCandidates().first(where: { $0.track.id == track.id }) {
            jumpToUpcomingCandidate(candidate)
        } else if let idx = activeQueue.firstIndex(where: { $0.id == track.id }) {
            guard canStartPlaying(activeQueue[idx]) else {
                ToastCenter.shared.show("请先切换到歌曲所属的音乐平台")
                return
            }
            advancingAfterFailure = false
            currentIndex = idx
            startPlaying(activeQueue[idx], userInitiated: true)
        } else {
            play(tracks: [track], source: .none)
        }
    }

    /// Insert a track right after the current one.
    func addToPlayNext(_ track: Track, playNow: Bool = false) {
        // FM advancing never reads playNextList, so an insert here would
        // silently never play and then be cleared by the next queue.
        guard !isFMMode else {
            ToastCenter.shared.show(String(localized: "私人漫游中不能添加下一首"))
            return
        }
        // A wrong-platform entry at the head blocks every manual
        // next (toast, entry kept) until it is removed by hand;
        // refuse it at insertion like play() does.
        guard canStartPlaying(track) else {
            ToastCenter.shared.show("请先切换到歌曲所属的音乐平台")
            return
        }
        // "Play now" means this song, not the head of an earlier
        // play-next list it was appended behind.
        if playNow { playNextList.insert(track, at: 0) } else { playNextList.append(track) }
        if playNow || currentTrack == nil {
            advanceToNext(userInitiated: true)
        } else {
            persistState()
            ToastCenter.shared.show(String(localized: "已添加到下一首播放"))
        }
    }

    func togglePlayPause() {
        if interruptionActive {
            // Record the intent; the interruption-end handler acts
            // on it. Playing into an active call, or resuming after
            // the user paused during it, are both wrong.
            wasPlayingBeforeInterruption.toggle()
            // Intent only: nothing is sounding during the
            // interruption, so `isPlaying` must not claim it is.
            isPlaying = false
            NowPlayingManager.shared.updateElapsed(progress, rate: 0)
            return
        }
        // Only a foreground load is cancelled by the toggle. A
        // background Qishui refill runs alongside playback: treating
        // it as a load here made pause/resume dead until it landed.
        if fmLoadID != nil || (isLoadingQishuiFeed && !qishuiBackgroundLoad) {
            pause()
            return
        }
        guard let track = currentTrack else { return }
        if !isPlaying, qishuiFeedDrained, source.qishuiFeed?.hasMore == true {
            advanceToNext(userInitiated: true)
            return
        }
        if isPlaying {
            advancingAfterFailure = false
            pause()
            return
        } else if !engine.hasCurrentItem {
            zzTrace("toggle restart resumeAt=\(progress)")
            // Restored session: re-resolve the source.
            startPlaying(track, resumeAt: progress, userInitiated: true)
            return
        } else {
            // Replaying an item that already ended (queue end, then
            // play again): the deck restarts it from 0, so its next
            // EOF is a new ending, not the consumed one.
            if engine.endedNaturally {
                queueDrainedAwaitingAppend = false
                endedItemID = nil
                endOfTrackClock = nil
                // A fresh cycle of the same item: the one-shot
                // failure retries spent in the last cycle must
                // not make this cycle's first transient failure
                // skip instead of re-resolving.
                customUnblockRetryGeneration = nil
                itemRetryGeneration = nil
                localRecoverySpent = false
                playedSeconds.reset()
            }
            // Arm the intent before the deck call: a refused resume
            // settled paused with `isPlaying` false and no intent,
            // so no watchdog ever nudged or failed it -- the song
            // sat at 0:00 behind a play icon. With intent recorded
            // the paused-intent watchdog nudges, then fails through
            // the ordinary paths; a pause tap in the window still
            // cancels via `pause()`.
            playbackIntentGeneration = resolveGeneration
            engine.play()
            zzTrace("toggle engine.play state=\(engine.state) t=\(String(describing: engine.currentPlaybackTime)) progress=\(progress)")
            isPlaying = true
            if isPlaying { scrobbleStartIfNeeded() }
        }
        NowPlayingManager.shared.updateElapsed(progress, rate: isPlaying ? 1 : 0)
    }

    /// Explicit play/pause intent from the remote commands. Routing
    /// those through `togglePlayPause` inverted them during an
    /// interruption (`isPlaying` is false while the resume intent is
    /// true, so "play" cancelled the resume and "pause" did nothing)
    /// and made "play" during a foreground load cancel the load.
    func setPlaybackIntent(_ playing: Bool) {
        if interruptionActive {
            wasPlayingBeforeInterruption = playing
            isPlaying = false
            NowPlayingManager.shared.updateElapsed(progress, rate: 0)
            return
        }
        if playing {
            // Already playing, or a foreground load is on its way to
            // playing: the intent is already satisfied.
            guard !isPlaying, fmLoadID == nil,
                  !(isLoadingQishuiFeed && !qishuiBackgroundLoad) else { return }
            togglePlayPause()
        } else {
            advancingAfterFailure = false
            pause()
        }
    }

    func pause() {
        queueDrainedAwaitingAppend = false
        playbackIntentGeneration = nil
        pausedIntentStall = nil
        frozenClockStall = nil
        pausedSeekStall = nil
        wasPlayingBeforeInterruption = false
        fmLoadID = nil
        fmAdvancePendingCount = 0
        fmAdvancePendingUserInitiated = false
        pendingAdvanceCount = 0
        qishuiAdvanceOwedByLoad = false
        qishuiAdvanceRetryID = UUID()
        cancelQishuiFeedLoad()
        // An offline scan completing after the pause (sleep timer,
        // remote pause) would start the next song over it; every
        // other loader is cancelled here, this one was not.
        offlineAdvancePendingCount = 0
        if offlineScan != nil {
            offlineScan?.cancel()
            offlineScan = nil
            offlineScanID = UUID()
            pendingAutoAdvance = false
            offlinePreviousPendingCount = 0
        }
        if let resolution = trackResolution, resolution.generation == resolveGeneration {
            resolveGeneration += 1
            resolution.task.cancel()
            trackResolution = nil
            clearEngine()
            releaseCurrentPlaybackResources()
        }
        if engine.hasCurrentItem { progress = livePlaybackTime }
        engine.pause()
        isPlaying = false
        AudioSpectrum.shared.reset()
        NowPlayingManager.shared.updateElapsed(progress, rate: 0)
        persistState()
    }

    func next() {
        advanceToNext(userInitiated: true)
    }

    func previous() {
        advancingAfterFailure = false
        if usesOfflineQueue, !isFMMode {
            previousOffline()
            return
        }
        // An inserted song interrupted something: back means that
        // something, with its queue position restored so the following
        // next/previous walk continues from there. Only while that
        // inserted song is still the one playing -- after a jump or
        // a natural advance the entry is stale and jumping through
        // it landed on a song from before the jump.
        if !isFMMode, let last = playNextHistory.last {
            if last.forTrackID != currentTrack?.id {
                playNextHistory.removeAll()
            } else {
                guard canStartPlaying(last.track) else {
                    ToastCenter.shared.show("请先切换到歌曲所属的音乐平台")
                    return
                }
                playNextHistory.removeLast()
                if activeQueue.indices.contains(last.queueIndex),
                   activeQueue[last.queueIndex].id == last.track.id {
                    currentIndex = last.queueIndex
                    startPlaying(last.track, userInitiated: true)
                    return
                }
                if let idx = activeQueue.firstIndex(where: { $0.id == last.track.id }) {
                    currentIndex = idx
                    startPlaying(last.track, userInitiated: true)
                    return
                }
                // The interrupted song left the queue meanwhile;
                // do not resurrect it -- fall through to the queue
                // neighbour of the current position.
            }
        }
        guard let idx = PlaybackAdvancePlan.previousIndex(
            queueCount: activeQueue.count, currentIndex: currentIndex,
            isFM: isFMMode, repeatMode: repeatMode) else { return }
        guard canStartPlaying(activeQueue[idx]) else {
            ToastCenter.shared.show("请先切换到歌曲所属的音乐平台")
            return
        }
        currentIndex = idx
        startPlaying(activeQueue[idx], userInitiated: true)
    }

    /// Offline previous scans backwards for a song on this device,
    /// like offline next scans forwards. The current song keeps
    /// sounding while the scan runs: finding nothing downloaded
    /// behind it leaves playback alone instead of stopping it on
    /// a missing-track alert for the immediate neighbour.
    private func previousOffline() {
        if offlineScan != nil, offlineScanID == offlinePreviousScanID {
            offlinePreviousPendingCount = min(offlinePreviousPendingCount + 1, 20)
            return
        }
        let repeatAll = repeatMode == .all && source.qishuiFeed == nil
        var candidates: [PlaybackQueueCandidate] = []
        var historyForTrackID: Int?
        if let last = playNextHistory.last {
            if last.forTrackID != currentTrack?.id {
                playNextHistory.removeAll()
            } else {
                historyForTrackID = last.forTrackID
                let interruptedIndex: Int? =
                    activeQueue.indices.contains(last.queueIndex)
                        && activeQueue[last.queueIndex].id == last.track.id
                    ? last.queueIndex
                    : activeQueue.firstIndex(where: { $0.id == last.track.id })
                if let interruptedIndex {
                    candidates = [.init(track: activeQueue[interruptedIndex],
                                        origin: .queue(interruptedIndex))]
                        + PlaybackQueuePlan.previousCandidates(
                            queue: activeQueue, currentIndex: interruptedIndex,
                            repeatAll: repeatAll)
                }
            }
        }
        if candidates.isEmpty {
            candidates = PlaybackQueuePlan.previousCandidates(
                queue: activeQueue, currentIndex: currentIndex,
                repeatAll: repeatAll)
        }
        let playable = candidates.filter { canStartPlaying($0.track) }
        guard !playable.isEmpty else {
            if !candidates.isEmpty {
                ToastCenter.shared.show("请先切换到歌曲所属的音乐平台")
            }
            return
        }
        offlineScan?.cancel()
        offlineAdvancePendingCount = 0
        let requestID = UUID()
        offlineScanID = requestID
        offlinePreviousScanID = requestID
        let generation = resolveGeneration
        let scope = offlineAccountScope
        let fromIndex = currentIndex
        let fromTrackID = currentTrack?.id
        offlineScan = Task { [weak self] in
            guard let self, !Task.isCancelled, self.offlineScanID == requestID else { return }
            let selected = try? await OfflineQueueSelector.firstAvailable(playable, scope: scope,
                quality: SettingsManager.shared.preferredPlaybackQuality.rawValue, store: .shared,
                isCached: { await self.isCachedForOffline($0) })
            guard !Task.isCancelled, self.offlineScanID == requestID,
                  self.resolveGeneration == generation,
                  self.offlineAccountScope == scope,
                  self.currentIndex == fromIndex,
                  self.currentTrack?.id == fromTrackID else {
                if let lease = selected?.lease { try? await OfflineStore.shared.release(lease) }
                return
            }
            self.offlineScan = nil
            guard let selected else {
                self.offlinePreviousPendingCount = 0
                ToastCenter.shared.show(String(localized: "没有上一首已下载歌曲"))
                return
            }
            // The queue may have been edited while the scan ran;
            // recompute from the rows as they now stand.
            guard self.stillHolds(selected.candidate) else {
                if let lease = selected.lease { try? await OfflineStore.shared.release(lease) }
                self.previousOffline()
                return
            }
            if let historyForTrackID,
               self.playNextHistory.last?.forTrackID == historyForTrackID {
                self.playNextHistory.removeLast()
            }
            if case .queue(let index) = selected.candidate.origin {
                self.currentIndex = index
            }
            let extraPresses = self.offlinePreviousPendingCount
            self.offlinePreviousPendingCount = 0
            self.startPlaying(selected.candidate.track, localLease: selected.lease,
                              userInitiated: true)
            if selected.skipped > 0 {
                ToastCenter.shared.show(String(localized: "已跳过 \(selected.skipped) 首未下载歌曲"))
            }
            // Each remembered press steps back one more downloaded
            // song; the first starts a scan, the rest are counted
            // by the entry guard above.
            for _ in 0..<extraPresses { self.previousOffline() }
        }
    }

    /// Recomputes the current lyric line, publishing only on a change.
    /// Uses the same media-time basis as karaoke word highlighting.
    private func updateLyricsCursor(at seconds: TimeInterval, wordByWord: Bool? = nil) {
        let wordTimed = (wordByWord ?? SettingsManager.shared.verbatimLyrics)
            && lyrics?.lines.contains(where: { $0.words?.isEmpty == false }) == true
        // Line lyrics lead by 0.2s. Authored word timing uses its original timestamps.
        lyricsCursor.synchronize(lyrics: lyrics, at: seconds, playing: isPlaying && !isBuffering && pendingSeek == nil,
            rate: Double(engine.rate), duration: duration, advanceTime: wordTimed ? 0 : 0.2, timeOffset: lyricsTimeOffset)
    }

    /// After a user adjustment (progress, lyrics timing/source, audio quality),
    /// wait until the engine is actually rendering again, then re-anchor the
    /// lyrics to its media time. A few follow-up checks catch a stream that
    /// settles late; they only redraw when the lyric clock has drifted.
    private func scheduleLyricsResync() {
        lyricsResync?.cancel()
        lyricsResync = Task { @MainActor [weak self] in
            let deadline = ContinuousClock.now + .seconds(20)
            while ContinuousClock.now < deadline {
                guard !Task.isCancelled, let self else { return }
                if self.pendingSeek == nil, !self.isBuffering, !self.isScrubbing,
                   self.engine.currentPlaybackTime != nil { break }
                try? await Task.sleep(for: .milliseconds(50))
            }
            for (index, delay) in [0, 400, 1200, 3000].enumerated() {
                if delay > 0 { try? await Task.sleep(for: .milliseconds(delay)) }
                guard !Task.isCancelled, let self else { return }
                self.resyncLyricsToPlayback(force: index == 0)
            }
        }
    }

    private func resyncLyricsToPlayback(force: Bool) {
        guard !isScrubbing, pendingSeek == nil, !isBuffering,
              let seconds = engine.currentPlaybackTime, seconds.isFinite else { return }
        let drift = abs(lyricsCursor.playbackTime - lyricsTimeOffset - seconds)
        progress = seconds
        updateLyricsCursor(at: seconds)
        if force || drift > 0.12 {
            zzTrace("lyricsResync t=\(seconds) drift=\(drift) force=\(force)")
            lyricsCursor.seekRevision &+= 1
            NowPlayingManager.shared.updateElapsed(seconds, rate: Double(engine.rate))
        }
    }

    func seek(to seconds: TimeInterval, completion: (@MainActor () -> Void)? = nil) {
        guard seconds.isFinite else { return }
        if offlineScan != nil, offlineScanID == offlinePreviousScanID {
            offlineScan?.cancel()
            offlineScan = nil
            offlineScanID = UUID()
            offlinePreviousPendingCount = 0
        }
        scheduleLyricsResync()
        cancelQishuiFeedLoad()
        // Seeking is choosing this song again: a remembered advance
        // (or armed backoff retry) from a background refill must not
        // jump away when the batch lands. The foreground-load cancel
        // above already clears the pending flag; the background path
        // deliberately survives, so clear it here.
        pendingAdvanceCount = 0
        qishuiAdvanceOwedByLoad = false
        queueDrainedAwaitingAppend = false
        qishuiAdvanceRetryID = UUID()
        // A seek re-arms the ending: seeking back after EOF (or to
        // the end) must let the next EOF advance instead of being
        // swallowed as the already-consumed one.
        endedItemID = nil
        // Seeking is choosing this song again: re-arm the one-shot
        // failure retries, or a stream that recovered once and is
        // seeked back would skip on its next transient failure
        // instead of re-resolving. (Repeat-one replay seeks to 0
        // through here too.)
        customUnblockRetryGeneration = nil
        itemRetryGeneration = nil
        localRecoverySpent = false
        playedSeconds.reset()
        qishuiFeedDrained = false
        cloudHistoryReporter.discontinuity()
        kugouReporter.willSeek(position: engine.currentPlaybackTime ?? progress)
        advancingAfterFailure = false
        // Bound the target by every duration we know. With none
        // known the seek used to be unbounded, and a target past
        // the real end left the deck stalled at EOF; an hour past
        // the current position still covers lyric/remote seeks
        // inside any normal song.
        let knownDuration = max(duration, currentTrack?.duration ?? 0,
            engine.playbackDuration(referenceDuration: currentTrack?.duration ?? duration) ?? 0)
        let ceiling = knownDuration > 0 ? knownDuration : max(progress, 0) + 3600
        let target = min(max(0, seconds), ceiling)
        // Remember the target for a stream that is still resolving (no
        // engine item yet) or being replaced (quality switch): the install
        // below would otherwise resume at the pre-seek position and the
        // seek would silently jump back. Cleared when a seek completes
        // on the live item or a new track starts.
        seekTargetDuringLoad = (resolveGeneration, target)
        zzTrace("seek target=\(target) item=\(engine.itemID != nil) state=\(engine.state) progress=\(progress)")
        progress = target
        guard let itemID = engine.itemID else {
            updateLyricsCursor(at: target)
            lyricsCursor.seekRevision &+= 1
            persistState()
            completion?()
            return
        }
        seekCompletion?()
        pendingSeek = (target, itemID)
        seekCompletion = completion
        endOfTrackClock = nil
        engine.seek(to: target)
        updateLyricsCursor(at: target)
        lyricsCursor.seekRevision &+= 1
        NowPlayingManager.shared.updateElapsed(target, rate: isPlaying ? 1 : 0)
        persistState()
    }

    /// Resolve first while the old stream keeps playing. Only swap after a
    /// usable URL arrives; the queue, lyrics and current play/pause state stay put.
    func switchAudioQuality(to quality: AudioQuality?, alwaysHighest: Bool) async {
        guard !isSwitchingAudioQuality else { return }
        let settings = SettingsManager.shared
        settings.alwaysHighestAudioQuality = alwaysHighest
        if let quality { settings.audioQuality = quality }
        guard let track = currentTrack else { return }
        guard networkState.connected else {
            ToastCenter.shared.show("音质偏好已保存，联网播放时生效")
            return
        }
        guard engine.hasCurrentItem, !isBuffering else {
            ToastCenter.shared.show("音质偏好已保存，下次载入时生效")
            return
        }
        let generation = resolveGeneration
        let scope = offlineAccountScope
        isSwitchingAudioQuality = true
        defer { isSwitchingAudioQuality = false }
        do {
            let url: URL
            let served: String?
            var qishuiOption: AudioQualityOption?
            var bitrate: Int?
            var durationMS: Int?
            var trial = false
            var external: ResolvedAudioSource?
            // alwaysHighest was just written to settings, so
            // preferredPlaybackQuality resolves its tier (.jymaster);
            // asking .hires here re-resolved this song one tier
            // below what every following song would get.
            let requestedQuality = alwaysHighest ? settings.preferredPlaybackQuality : (quality ?? settings.preferredPlaybackQuality)
            let resolution = await UnblockResolver.resolveMusicSource(
                track,
                quality: requestedQuality,
                excluding: [],
                purpose: .qualitySwitch)
            guard !Task.isCancelled, generation == resolveGeneration,
                  currentTrack?.id == track.id, scope == offlineAccountScope else { return }
            guard let resolved = resolution.source else {
                // Name the actual failure (logged out, no sources,
                // every source failed) when the resolve recorded
                // one; only an unexplained miss reads as the tier
                // being unsupported. The switch slot is separate
                // from playback's, so this cannot steal or plant a
                // playback toast.
                let reason = CustomUnblockSource.takeLastFailureReason(
                    forTitle: track.name, purpose: .qualitySwitch)
                ToastCenter.shared.show(reason.map { "\($0)，继续原音质播放" }
                    ?? "服务器暂不支持此音质，继续原音质播放")
                return
            }
            url = resolved.url
            served = resolved.quality?.rawValue
            external = resolved
            bitrate = resolved.bitrate
            durationMS = nil
            let actual = served.flatMap(AudioQuality.init(rawValue:))
            if let served, served == servedQuality, external?.id == currentUnblockSourceID, trial == isTrial {
                if let actual, !alwaysHighest, actual != requestedQuality {
                    ToastCenter.shared.show("当前可播放音质为\(actual.displayName)")
                }
                return
            }
            let position = livePlaybackTime
            let previousURL = engine.sourceURL
            let previousQuality = servedQuality
            let previousQishuiQualityOption = servedQishuiQualityOption
            let previousBitrate = reportingBitrate
            let previousDuration = duration
            let previousTrial = isTrial
            let previousUnblock = unblockSource
            let previousExternalTitle = externalQualityTitle
            let previousExternalBitrate = externalBitrate
            let previousSourceID = currentUnblockSourceID
            // Hold a file lease until the replacement succeeds, so a cache trim
            // cannot remove the rollback file while the new stream is buffering.
            let previousCacheLease = audioCacheLease
            let previousOfflineLease = offlinePlaybackLease
            audioCacheLease = nil
            offlinePlaybackLease = nil
            var transferredPreviousLeases = false
            defer {
                isReplacingQualityStream = false
                if !transferredPreviousLeases {
                    if let previousCacheLease { releaseAudioCacheLease(previousCacheLease) }
                    if let previousOfflineLease {
                        Task { try? await OfflineStore.shared.release(previousOfflineLease) }
                    }
                }
            }
            isReplacingQualityStream = true
            progress = position
            servedQuality = served
            servedQishuiQualityOption = qishuiOption
            reportingBitrate = bitrate
            isTrial = trial
            unblockSource = external?.displayName
            externalQualityTitle = external?.title
            externalBitrate = external?.bitrate
            if let external { reportingBitrate = external.bitrate.map { $0 / 1000 } }
            currentUnblockSourceID = external?.id
            AudioSpectrum.shared.beginPreparing()
            let loaded = await loadResolvedURL(track, url: url, durationMS: durationMS,
                generation: generation, resumeAt: position)
            guard generation == resolveGeneration, currentTrack?.id == track.id else { return }
            if case .loaded = loaded {
                scheduleLyricsResync()
                persistState()
                if let actual, !alwaysHighest, actual != requestedQuality {
                    ToastCenter.shared.show("当前可播放音质为\(actual.displayName)")
                }
            } else if let previousURL {
                servedQuality = previousQuality
                servedQishuiQualityOption = previousQishuiQualityOption
                reportingBitrate = previousBitrate
                duration = previousDuration
                NowPlayingManager.shared.updateMetadata(for: track, duration: duration)
                isTrial = previousTrial
                unblockSource = previousUnblock
                externalQualityTitle = previousExternalTitle
                externalBitrate = previousExternalBitrate
                currentUnblockSourceID = previousSourceID
                transferredPreviousLeases = true
                // No stream-cache write on rollback: the writer
                // keys by the (new) preferred tier, so the old
                // stream's bytes would land in the cache labelled
                // as the new quality.
                let restored = await installResolvedAsset(AVURLAsset(url: previousURL), for: track,
                    generation: generation, durationMS: nil,
                    remoteURL: previousURL.isFileURL ? nil : previousURL,
                    cacheLease: previousCacheLease, offlineLease: previousOfflineLease,
                    resumeAt: position, writesStreamCache: false)
                guard generation == resolveGeneration, currentTrack?.id == track.id else { return }
                if case .loaded = restored {
                    scheduleLyricsResync()
                    ToastCenter.shared.show("音质切换失败，已恢复原音源")
                } else {
                    ToastCenter.shared.show("音质切换失败，请重试播放")
                }
            }
        } catch is CancellationError { return }
        catch {
            guard generation == resolveGeneration, currentTrack?.id == track.id else { return }
            ToastCenter.shared.show("音质切换失败，继续原音质播放")
        }
    }

    private func finishSeek() {
        guard let pendingSeek, engine.itemID == pendingSeek.itemID else { return }
        self.pendingSeek = nil
        progress = livePlaybackTime
        zzTrace("finishSeek progress=\(progress)")
        updateLyricsCursor(at: progress)
        lyricsCursor.seekRevision &+= 1
        NowPlayingManager.shared.updateElapsed(progress, rate: Double(engine.rate))
        let completion = seekCompletion
        seekCompletion = nil
        pausedSeekStall = nil
        // A seek completing on the old stream while a quality
        // switch resolves must not drop the target the
        // replacement install is about to land on; that install
        // clears it once loaded.
        if !isSwitchingAudioQuality, !isReplacingQualityStream {
            seekTargetDuringLoad = nil
        }
        completion?()
        persistState()
    }

    private func clearEngine() {
        engineInstallationID = UUID()
        engine.onStateChanged = nil
        engine.onSeekCompleted = nil
        engine.onEnded = nil
        engine.onFailure = nil
        pendingSeek = nil
        pausedSeekStall = nil
        let completion = seekCompletion
        seekCompletion = nil
        engine.clear()
        engine.httpDataSink = nil
        isBuffering = false
        completion?()
    }

    /// Reanchor from the engine before showing lyrics after system overlays or
    /// background suspension; a projected clock may span missed engine events.
    func refreshPlaybackPresentation() {
        samplePlaybackClock()
        updateLyricsCursor(at: livePlaybackTime)
        lyricsCursor.seekRevision &+= 1
    }

    private func samplePlaybackClock() {
        // Before the seek/scrub guard: a seek into an unbuffered
        // region that never arrives is exactly a stall, and the
        // pending seek must not disable its watchdog.
        checkBufferingStall()
        guard !isScrubbing, pendingSeek == nil,
              let seconds = engine.currentPlaybackTime, seconds.isFinite else { return }
        let engineState = engine.state
        // The failure streak ends once a song has actually played
        // for a few seconds, not when its asset merely loaded and
        // not because its position is past five seconds: resetting
        // on load (or on a resume/seek landing deep in the song)
        // let a queue of streams that each die seconds in skip
        // forever (repeat-all never reached the five-failure stop).
        if playedSeconds.sample(
            position: seconds,
            advancing: isPlaying && engineState == .playing && !isBuffering),
           consecutiveFailures != 0 {
            consecutiveFailures = 0
        }
        samplePlaybackReporting(position: seconds, advancing: isPlaying && engineState == .playing && !isBuffering)
        updateLyricsCursor(at: seconds)
        if let actualDuration = engine.playbackDuration(referenceDuration: currentTrack?.duration ?? duration), abs(actualDuration - duration) > 0.1 {
            duration = actualDuration
            if let track = currentTrack { NowPlayingManager.shared.updateMetadata(for: track, duration: duration) }
        }
        if abs(seconds - progress) > 0.45 {
            progress = seconds
            NowPlayingManager.shared.updateElapsed(seconds, rate: Double(engine.rate))
        }
        // Server warm-up of the next six tracks fires as soon as
        // the current song starts (see scheduleUpdatePrefetch);
        // the clock only re-checks when the last attempt is stale
        // (failed 30s ago, or accepted 3 minutes ago -- 202 means
        // queued, not resolved, so re-ask while there is still
        // time before the skip).
        // The old trigger waited until 90s from the end, so an
        // early skip or tap on "next" always paid a cold resolve.
        if let attempt = warmAttempt {
            let age = Date().timeIntervalSince(attempt.at)
            if (!attempt.succeeded && age >= 30)
                || (attempt.succeeded && age >= 180) {
                warmNextSourceIfNeeded()
            }
        } else {
            warmNextSourceIfNeeded()
        }
        // The queue cache-fill window opens in stages (see
        // PrefetchWindowPlan): the next song alone starts landing
        // a few seconds in, the full window at 10s --
        // widening the same window, not restarting it -- so an
        // early skip is a local file instead of a resolve plus
        // CDN buffering. A current song playing from a local
        // file has no stream to protect, so its full window
        // opens at once. The old 90s-from-the-end opening left
        // every skip before that point on the network path, and
        // waiting the whole 10s for even the next song left a
        // run of quick skips on it too.
        if isPlaying, duration.isFinite, duration > 0,
           PrefetchWindowPlan.shouldOpenNext(position: seconds, duration: duration),
           currentTrack?.id != queuePrefetchNextTrackID {
            queuePrefetchNextTrackID = currentTrack?.id
            scheduleUpdatePrefetch()
        }
        if isPlaying, duration.isFinite, duration > 0,
           PrefetchWindowPlan.shouldOpen(position: seconds, duration: duration)
               || engine.sourceURL?.isFileURL == true,
           currentTrack?.id != queuePrefetchWindowTrackID {
            queuePrefetchWindowTrackID = currentTrack?.id
            queuePrefetchNextTrackID = currentTrack?.id
            scheduleUpdatePrefetch()
        }
        if isPlaying,
           duration.isFinite, duration > 1,
           engine.itemID != endedItemID {
            if engine.endedNaturally {
                endOfTrackClock = nil
                handleItemEnded()
                return
            }
            if seconds >= duration - 0.35, !isBuffering {
                // The deck EOF delegate is delivered on the main actor and can
                // arrive late or be skipped while the app is on the lock
                // screen. When the clock stays parked at the terminal
                // position (normal playback moves it every frame), advancing
                // here is idempotent with the delegate via `endedItemID`.
                if let stalled = endOfTrackClock, abs(stalled.seconds - seconds) < 0.01 {
                    if Date().timeIntervalSince(stalled.since) >= 0.8 {
                        endOfTrackClock = nil
                        handleItemEnded()
                        return
                    }
                } else {
                    endOfTrackClock = (seconds, .now)
                }
            } else {
                endOfTrackClock = nil
            }
        } else {
            endOfTrackClock = nil
        }
        if isPlaying, lastPlaybackCheckpoint.duration(to: .now) >= .seconds(20) { persistState() }
    }

    /// The mid-play stall watchdog (see `PlaybackStallPlan`): a
    /// loaded stream whose buffering makes no position progress
    /// for the whole window is failed through the ordinary engine
    /// failure paths -- one fresh-address retry resuming where it
    /// stalled, then the counted skip/stop -- instead of spinning
    /// forever. Paused, interrupted and quality-replacement
    /// buffering never counts, and recovery or any position
    /// progress resets the episode, so a weak network that is
    /// still delivering is left alone.
    private func checkBufferingStall() {
        checkPendingSeekStall()
        checkPausedIntentStall()
        checkFrozenClockStall()
        guard isPlaying, !interruptionActive, isBuffering,
              engine.state == .loading, engine.hasCurrentItem,
              !isReplacingQualityStream,
              let track = currentTrack else {
            bufferingStall = nil
            return
        }
        let position = livePlaybackTime
        let now = Date()
        guard let episode = bufferingStall,
              episode.installationID == engineInstallationID else {
            bufferingStall = (engineInstallationID, position, 0, now)
            return
        }
        // Any real movement re-anchors: forward is delivery, a
        // jump either way is a new seek target with its own window.
        let advanced = abs(position - episode.position) > 0.25
        let elapsed = PlaybackWatchdogPlan.creditedElapsed(
            previous: episode.elapsed, gap: now.timeIntervalSince(episode.lastSampleAt))
        guard PlaybackStallPlan.shouldFail(
            bufferingFor: elapsed,
            positionAdvanced: advanced) else {
            bufferingStall = advanced
                ? (engineInstallationID, position, 0, now)
                : (engineInstallationID, episode.position, elapsed, now)
            return
        }
        bufferingStall = nil
        let generation = resolveGeneration
        lastStreamFailureReason = "播放缓冲超时"
        if let sourceID = currentUnblockSourceID {
            handleUnblockItemFailure(track: track, generation: generation, sourceID: sourceID)
        } else {
            handleItemFailure(track: track, generation: generation,
                              remoteURL: engine.sourceURL, durationMS: nil,
                              error: URLError(.timedOut))
        }
    }

    /// A pending seek the deck will never report completing, or
    /// one stalled while paused. Completion only fires on the
    /// deck's transition to `.playing`: a seek dropped by a
    /// playerless deck, or settled without that transition, left
    /// `pendingSeek` set forever, and the clock sampler's
    /// pending-seek guard froze progress, lyrics and the EOF
    /// fallback with it. A paused seek into an unbuffered region
    /// is the other half: the buffering watchdog requires
    /// playing intent, so it spun with no timeout. Settle the
    /// lost completion; cancel the stalled paused seek (the
    /// deck keeps the seek request, so pressing play resumes
    /// toward the same target under the playing watchdogs).
    private func checkPendingSeekStall() {
        guard let pendingSeek, engine.itemID == pendingSeek.itemID,
              !isSwitchingAudioQuality, !isReplacingQualityStream else {
            pausedSeekStall = nil
            return
        }
        if !engine.seekInFlight, engine.state != .loading {
            pausedSeekStall = nil
            finishSeek()
            return
        }
        guard !isPlaying, !interruptionActive, engine.state == .loading else {
            pausedSeekStall = nil
            return
        }
        let now = Date()
        guard let episode = pausedSeekStall, episode.itemID == pendingSeek.itemID else {
            pausedSeekStall = (pendingSeek.itemID, 0, now)
            return
        }
        let elapsed = PlaybackWatchdogPlan.creditedElapsed(
            previous: episode.elapsed, gap: now.timeIntervalSince(episode.lastSampleAt))
        guard elapsed >= PlaybackStallPlan.timeout else {
            pausedSeekStall = (episode.itemID, elapsed, now)
            return
        }
        pausedSeekStall = nil
        self.pendingSeek = nil
        let completion = seekCompletion
        seekCompletion = nil
        engine.cancelSeek()
        isBuffering = false
        progress = pendingSeek.target
        updateLyricsCursor(at: progress)
        lyricsCursor.seekRevision &+= 1
        NowPlayingManager.shared.updateElapsed(progress, rate: 0)
        persistState()
        ToastCenter.shared.show(String(localized: "网络太慢，定位未完成，点播放继续"))
        completion?()
    }

    /// The buffering watchdog's blind spot: a loaded item paused
    /// while this generation still wants playback. A listener
    /// pause clears the intent (and `isPlaying`), an interruption
    /// suppresses it, and a resolution still in flight owns the
    /// install -- none of those count. Anything else sitting
    /// paused is a deck that settled without playing: nudge once,
    /// then fail through the ordinary paths instead of freezing
    /// at 0:00 (see `PlaybackPausedIntentPlan`).
    private func checkPausedIntentStall() {
        guard isPlaying || playbackIntentGeneration == resolveGeneration,
              !interruptionActive, !isReplacingQualityStream,
              trackResolution == nil,
              engine.state == .paused, engine.hasCurrentItem,
              !engine.endedNaturally,
              let track = currentTrack else {
            pausedIntentStall = nil
            return
        }
        let now = Date()
        guard let episode = pausedIntentStall,
              episode.installationID == engineInstallationID else {
            pausedIntentStall = (engineInstallationID, 0, now, false)
            return
        }
        let elapsed = PlaybackWatchdogPlan.creditedElapsed(
            previous: episode.elapsed, gap: now.timeIntervalSince(episode.lastSampleAt))
        switch PlaybackPausedIntentPlan.action(
            pausedFor: elapsed,
            nudged: episode.nudged) {
        case .wait:
            pausedIntentStall = (episode.installationID, elapsed, now, episode.nudged)
            return
        case .nudge:
            pausedIntentStall = (episode.installationID, elapsed, now, true)
            isPlaying = true
            engine.play()
        case .fail:
            pausedIntentStall = nil
            let generation = resolveGeneration
            lastStreamFailureReason = "播放未能开始"
            if let sourceID = currentUnblockSourceID {
                handleUnblockItemFailure(track: track, generation: generation, sourceID: sourceID)
            } else {
                handleItemFailure(track: track, generation: generation,
                                  remoteURL: engine.sourceURL, durationMS: nil,
                                  error: URLError(.timedOut))
            }
        }
    }

    /// The `.playing` blind spot (see `PlaybackFrozenClockPlan`):
    /// intent on, deck claims playing, clock frozen. Scrubbing, a
    /// pending seek, quality replacement and the parked-at-EOF
    /// position are not stalls. Credited sampler time (see
    /// `PlaybackWatchdogPlan`) replaces the old sampling-gap
    /// re-anchor, which reset the episode on every lock-screen
    /// sample and let a frozen deck hang there forever.
    private func checkFrozenClockStall() {
        let now = Date()
        guard isPlaying, !interruptionActive, !isBuffering,
              !isReplacingQualityStream, !isScrubbing, pendingSeek == nil,
              trackResolution == nil,
              engine.state == .playing, engine.hasCurrentItem,
              !engine.endedNaturally,
              let track = currentTrack,
              let position = engine.currentPlaybackTime, position.isFinite,
              duration <= 0 || position < duration - 1 else {
            frozenClockStall = nil
            return
        }
        guard let episode = frozenClockStall,
              episode.installationID == engineInstallationID else {
            frozenClockStall = (engineInstallationID, position, 0, now, false)
            return
        }
        let moved = abs(position - episode.position) > 0.25
        let elapsed = PlaybackWatchdogPlan.creditedElapsed(
            previous: episode.elapsed, gap: now.timeIntervalSince(episode.lastSampleAt))
        switch PlaybackFrozenClockPlan.action(
            frozenFor: elapsed,
            nudged: episode.nudged, positionMoved: moved) {
        case .wait:
            frozenClockStall = moved
                ? (engineInstallationID, position, 0, now, false)
                : (engineInstallationID, episode.position, elapsed, now, episode.nudged)
        case .nudge:
            frozenClockStall = (episode.installationID, episode.position, elapsed, now, true)
            engine.play()
        case .fail:
            frozenClockStall = nil
            let generation = resolveGeneration
            lastStreamFailureReason = "播放未能继续"
            if let sourceID = currentUnblockSourceID {
                handleUnblockItemFailure(track: track, generation: generation, sourceID: sourceID)
            } else {
                handleItemFailure(track: track, generation: generation,
                                  remoteURL: engine.sourceURL, durationMS: nil,
                                  error: URLError(.timedOut))
            }
        }
    }

    func toggleShuffle() {
        guard !isFMMode else { return }
        let wasShuffled = shuffleEnabled
        // Occurrence of the current copy among its duplicates in the
        // order being left, so toggling does not teleport the playhead
        // to the first copy of a repeated song.
        let occurrence = currentTrack.map { current in
            activeQueue.prefix(max(0, currentIndex + 1)).filter { $0.id == current.id }.count - 1
        } ?? 0
        // Listed slot for an inserted current song, derived from
        // the interrupted song in the order being left (before
        // the flip changes what `activeQueue` means).
        let insertedSlot = currentTrack.map { current in
            PlaybackQueuePlan.insertedCurrentSlot(
                queue: queue, activeQueue: activeQueue,
                currentIndex: currentIndex, currentID: current.id,
                historyTrackID: playNextHistory.last?.track.id,
                historyQueueIndex: playNextHistory.last?.queueIndex,
                historyForTrackID: playNextHistory.last?.forTrackID)
        } ?? 0
        shuffleEnabled.toggle()
        guard let current = currentTrack else {
            // No playhead to keep: the shuffled order must still be
            // built from the queue (a restored/legacy queue with no
            // current song left `activeQueue` empty or stale, so
            // upcoming/next saw nothing), and a stale index hid the
            // head of the list from the upcoming derivation.
            shuffledQueue = shuffleEnabled ? queue.shuffled() : []
            currentIndex = -1
            // No persistState: with no current song the session is
            // nil and persisting would erase a restored legacy
            // queue; the shuffle preference itself is already
            // saved by its didSet.
            return
        }
        if shuffleEnabled {
            // Leaving the listed order: currentIndex is the exact
            // queue occurrence being kept at the head.
            reshuffle(keeping: current, atQueueIndex: wasShuffled ? nil : currentIndex)
            currentIndex = 0
            // The current song arrived via play-next and is not a
            // queue member: reshuffle put it in the shuffled order
            // only, so the two orders drifted apart in length and
            // membership. Splice it into the listed order after the
            // song it interrupted so both orders hold the same songs.
            if queue.filter({ $0.id == current.id }).count
                < shuffledQueue.filter({ $0.id == current.id }).count {
                queue.insert(current, at: min(insertedSlot, queue.count))
            }
        } else {
            let copies = queue.indices.filter { queue[$0].id == current.id }
            if copies.isEmpty {
                // Play-next insert with no queue copy: give it the
                // listed slot after the interrupted song instead of
                // teleporting the playhead to the queue head.
                let slot = min(insertedSlot, queue.count)
                queue.insert(current, at: slot)
                currentIndex = slot
            } else {
                currentIndex = copies.indices.contains(occurrence)
                    ? copies[occurrence] : (copies.first ?? 0)
            }
        }
        persistState()
    }

    func cycleRepeatMode() {
        guard !isFMMode else { return }
        setRepeatMode(repeatMode.next)
    }

    /// Remote-command entry point: repeatMode's didSet only writes
    /// UserDefaults, but a restored session's repeatMode overrides that,
    /// so the session must be persisted too or the change reverts on
    /// relaunch.
    func setRepeatMode(_ mode: RepeatMode) {
        guard !isFMMode else { return }
        repeatMode = mode
        persistState()
    }

    /// The transport row's loop mode, derived from the two switches,
    /// reported truthfully: repeat off with no shuffle is `.off`, not
    /// sequential loop.
    var loopMode: LoopMode {
        // Repeat-one wins over shuffle at end of track, so it must
        // win here too: the menu/remote can set repeat-one while
        // shuffle is on, and reporting .shuffle showed 随机循环
        // while the song looped itself.
        if repeatMode == .one { return .one }
        if shuffleEnabled { return .shuffle }
        switch repeatMode {
        case .one: return .one
        case .all: return .all
        case .off: return .off
        }
    }

    /// 顺序播放 → 单曲循环 → 随机循环 → 顺序循环 → 顺序播放…
    /// Sets the (repeatMode, shuffleEnabled) pair for the next mode:
    /// off = (.off, off), single = (.one, off), shuffle = (.all, on),
    /// sequential = (.all, off). The cycle must return to off: the
    /// old three-state walk left no way back to plain sequential
    /// playback from this button once it had been tapped.
    /// Both switches persist (UserDefaults + session via persistState
    /// below / toggleShuffle); the session copy wins on relaunch, so it
    /// must be written even when only repeatMode changed.
    func cycleLoopMode() {
        guard !isFMMode else { return }
        switch loopMode {
        case .off:
            repeatMode = .one
            if shuffleEnabled { toggleShuffle() }
        case .one:
            repeatMode = .all
            if !shuffleEnabled { toggleShuffle() }
        case .shuffle:
            repeatMode = .all
            if shuffleEnabled { toggleShuffle() }
        case .all:
            repeatMode = .off
            if shuffleEnabled { toggleShuffle() }
        }
        persistState()
    }

    /// Jump to a track in the upcoming list (queue panel click). A
    /// repeated song jumps to its first upcoming occurrence — never a
    /// copy already played, and never the current copy via wrap.
    func jumpTo(_ track: Track) {
        if let candidate = nextCandidates().first(where: {
            $0.track.id == track.id && $0.origin != .queue(currentIndex)
        }) {
            jumpToUpcomingCandidate(candidate)
            return
        }
        if let idx = activeQueue.firstIndex(where: { $0.id == track.id }) {
            guard canStartPlaying(activeQueue[idx]) else {
                ToastCenter.shared.show("请先切换到歌曲所属的音乐平台")
                return
            }
            advancingAfterFailure = false
            currentIndex = idx
            startPlaying(activeQueue[idx], userInitiated: true)
        }
    }

    /// Removes the first upcoming occurrence of the song; copies behind
    /// the playhead and the current copy stay.
    func removeFromUpcoming(_ track: Track) {
        guard let candidate = nextCandidates().first(where: {
            $0.track.id == track.id && $0.origin != .queue(currentIndex)
        }) else {
            if track.id == currentTrack?.id {
                ToastCenter.shared.show(String(localized: "正在播放的歌曲不能从待播清单移除"))
            }
            return
        }
        removeUpcomingCandidate(candidate)
        persistState()
        prefetchQishuiContinuationIfNeeded()
    }

    private func jumpToUpcomingCandidate(_ candidate: PlaybackQueueCandidate) {
        guard canStartPlaying(candidate.track) else {
            ToastCenter.shared.show("请先切换到歌曲所属的音乐平台")
            return
        }
        advancingAfterFailure = false
        switch candidate.origin {
        case .inserted(let offset):
            recordPlayNextHistory(for: candidate.track)
            playNextList.removeSubrange(0...offset)
        case .queue(let offset):
            if !playNextList.isEmpty { playNextList.removeAll() }
            currentIndex = offset
        case .fm(let offset):
            fmUpcoming.removeSubrange(0...offset)
        }
        startPlaying(candidate.track, userInitiated: true)
    }

    private func removeUpcomingCandidate(_ candidate: PlaybackQueueCandidate) {
        switch candidate.origin {
        case .inserted(let offset): playNextList.remove(at: offset)
        case .queue(let offset): removeQueueRow(at: offset, track: candidate.track)
        case .fm(let offset): fmUpcoming.remove(at: offset)
        }
    }

    /// Queue rows carry their occurrence, so a repeated song selects the row
    /// the listener clicked rather than its first occurrence.
    func jumpToUpcoming(at index: Int, matching trackID: Int) {
        guard let selected = upcomingCandidate(at: index, matching: trackID) else { return }
        jumpToUpcomingCandidate(selected)
    }

    /// Removes the row itself: a repeated song leaves the occurrence the
    /// listener chose, not its first one, so the current index stays put.
    func removeUpcoming(at index: Int, matching trackID: Int) {
        guard let selected = upcomingCandidate(at: index, matching: trackID) else { return }
        // The wrap-around copy of the current song is the current
        // occurrence itself; it cannot leave the future without
        // removing what is playing.
        guard selected.origin != .queue(currentIndex) else {
            ToastCenter.shared.show(String(localized: "正在播放的歌曲不能从待播清单移除"))
            return
        }
        removeUpcomingCandidate(selected)
        persistState()
        prefetchQishuiContinuationIfNeeded()
    }

    /// Match the displayed snapshot so a drag cannot edit a different row if
    /// playback advances before it is dropped. Index-based movement preserves
    /// separate occurrences of the same song.
    @discardableResult
    func moveUpcoming(from offsets: IndexSet, to destination: Int, matching trackIDs: [Int]) -> Bool {
        guard !isFMMode else {
            ToastCenter.shared.show(String(localized: "私人漫游中不能调整待播顺序"))
            return false
        }
        let repeatAll = repeatMode == .all && source.qishuiFeed == nil
        // The current song's wrap row cannot move within one cycle;
        // say so instead of silently snapping back.
        if repeatAll, currentIndex >= 0 {
            let currentCopyRow = playNextList.count
                + max(0, activeQueue.count - currentIndex - 1) + currentIndex
            if offsets.contains(currentCopyRow) {
                ToastCenter.shared.show(String(localized: "正在播放的歌曲不能调整待播顺序"))
                return false
            }
        }
        guard upcomingTracks.map(\.id) == trackIDs,
              offsets.allSatisfy({ trackIDs.indices.contains($0) }),
              (0...trackIDs.count).contains(destination) else { return false }
        // No queue row for the playhead (the current song arrived
        // via play-next over an empty queue): priority rows still
        // reorder among themselves instead of snapping back.
        if !activeQueue.indices.contains(currentIndex),
           offsets.allSatisfy({ playNextList.indices.contains($0) }),
           destination <= playNextList.count,
           let reorderedInserted = PlaybackQueuePlan.reorderingInserted(
               playNextList, from: offsets, to: destination) {
            playNextList = reorderedInserted
            persistState()
            prefetchQishuiContinuationIfNeeded()
            return true
        }
        guard let reordered = PlaybackQueuePlan.reorderingUpcoming(
                queue: activeQueue, currentIndex: currentIndex, inserted: playNextList,
                from: offsets, to: destination, repeatAll: repeatAll
              ) else { return false }
        if shuffleEnabled {
            // Keep the canonical order's membership in sync when priority
            // entries are promoted; only the active shuffled order is edited.
            queue.append(contentsOf: playNextList)
            shuffledQueue = reordered
        } else {
            queue = reordered
        }
        playNextList.removeAll()
        persistState()
        prefetchQishuiContinuationIfNeeded()
        return true
    }

    /// The row sits after the current index in the active order; the other
    /// order drops one copy of the same song so both stay the same length.
    private func removeQueueRow(at offset: Int, track: Track) {
        // The other order drops the same occurrence: an exact
        // match first, since duplicate ids can carry different
        // metadata and removing the first id match could drop a
        // different copy than the row the listener chose.
        func dropCopy(from order: inout [Track]) {
            if let idx = order.firstIndex(of: track)
                ?? order.firstIndex(where: { $0.id == track.id }) {
                order.remove(at: idx)
            }
        }
        if shuffleEnabled {
            shuffledQueue.remove(at: offset)
            dropCopy(from: &queue)
        } else {
            queue.remove(at: offset)
            dropCopy(from: &shuffledQueue)
        }
        // A repeat-all wrap row sits before the playhead in the active
        // order; removing it shifts the current occurrence down one.
        if offset < currentIndex { currentIndex -= 1 }
    }

    /// The row at `index` of `upcomingTracks`, if it still shows
    /// `trackID` — same derivation as the displayed list, FM and
    /// repeat-all wrap included.
    private func upcomingCandidate(at index: Int, matching trackID: Int) -> PlaybackQueueCandidate? {
        let candidates = Array(nextCandidates().prefix(max(0, index + 1)))
        guard candidates.indices.contains(index), candidates[index].track.id == trackID else { return nil }
        return candidates[index]
    }

    // MARK: - Personal FM

    func startFM(qqScene: QQMusicRecommendationMode? = nil) {
        let switchesScene = qqScene?.id != qqFMSceneID
        guard fmLoadID == nil, !isFMMode || !isPlaying || switchesScene else { return }
        // Already in FM, paused on a song, same scene: the entry
        // points mean "come back", not "wipe the queue and skip the
        // paused song" (CarPlay already special-cases this; the
        // home/FM buttons did not).
        if isFMMode, !switchesScene, currentTrack != nil {
            togglePlayPause()
            return
        }
        if MusicProviderContext.shared.current == .qq {
            PlatformMusicAPI.shared.resetQQFM(scene: qqScene)
            // Songs prefetched for another mode must not play in this one.
            if switchesScene { fmUpcoming = [] }
            qqFMSceneID = qqScene?.id
        }
        resetQishuiContinuation()
        qishuiFeedDrained = false
        recordRecent(.fm)
        enterFMPreferences()
        playNextHistory.removeAll()
        isFMMode = true
        shuffleEnabled = false
        repeatMode = .off
        queueSessionID = UUID()
        queueDrainedAwaitingAppend = false
        queue = []
        shuffledQueue = []
        playNextList = []
        currentIndex = -1
        source = .none
        Task { await fmAdvance(userInitiated: true) }
    }

    func fmNext() {
        guard isFMMode else { return }
        Task { await fmAdvance(extraAdvanceIfLoading: true, userInitiated: true) }
    }

    func fmTrash() {
        guard isFMMode, let track = currentTrack else { return }
        Task {
            await fmAdvance(userInitiated: true)
            try? await NeteaseAPI.fmTrash(id: track.id)
        }
    }

    /// - Parameter extraAdvanceIfLoading: a listener "next" that
    ///   arrives while the foreground refill is loading is a second
    ///   skip on top of the one the load is already performing, so
    ///   remember it instead of swallowing it. Trash/start/auto
    ///   advances pass false: the load's own advance is theirs.
    /// - Parameter userInitiated: a manual next/trash (or starting
    ///   FM) is a manual start for the song it lands on: it bypasses
    ///   the 60-second failure memory and clears the failure streak.
    ///   Automatic advances (EOF, failure skip, refill continuation)
    ///   pass false and keep both.
    private func fmAdvance(extraAdvanceIfLoading: Bool = false, userInitiated: Bool = false) async {
        guard isFMMode else { return }
        if fmLoadID != nil {
            if extraAdvanceIfLoading { fmAdvancePendingCount = min(fmAdvancePendingCount + 1, 20) }
            // Even when the load's own advance is this tap's (trash),
            // its start must still count as manual.
            if userInitiated { fmAdvancePendingUserInitiated = true }
            return
        }
        if usesOfflineQueue {
            advanceOffline(userInitiated: userInitiated)
            return
        }
        // The top-up fetch is still running and nothing is queued yet:
        // remember the advance instead of starting a second refill
        // (which paused playback and raced the first fetch).
        if fmUpcoming.isEmpty, fmRefillInFlight {
            fmAdvancePendingCount = min(fmAdvancePendingCount + 1, 20)
            if userInitiated { fmAdvancePendingUserInitiated = true }
            return
        }
        if fmUpcoming.isEmpty {
            // The servicing pause must not erase extra advances
            // remembered for this very refill (a recursive call
            // after an empty top-up landed here and lost them).
            let rememberedFMAdvances = fmAdvancePendingCount
            let rememberedFMManual = fmAdvancePendingUserInitiated
            pause()
            fmAdvancePendingCount = rememberedFMAdvances
            fmAdvancePendingUserInitiated = rememberedFMManual
            let requestID = UUID()
            fmLoadID = requestID
            // A batch that only repeats the playing song is an
            // empty refill: filtering inside the fetch lets the
            // refill's retries draw again instead of landing the
            // swipe back on the same song.
            let currentID = currentTrack?.id
            let refill = await PersonalFMRefill.load(fetch: {
                PersonalFMPlan.fresh(try await NeteaseAPI.personalFM(),
                                     currentID: currentID, upcoming: [])
            }) { self.fmLoadID == requestID }
            if refill == .superseded { return }
            if case .loaded(let tracks) = refill { fmUpcoming = tracks }
            fmLoadID = nil
        }
        guard !fmUpcoming.isEmpty else {
            fmAdvancePendingCount = 0
            fmAdvancePendingUserInitiated = false
            advancingAfterFailure = false
            return
        }
        let track = fmUpcoming.removeFirst()
        pendingAutoAdvance = true
        // A manual tap that arrived during the refill belongs to
        // this start; when an extra advance is also remembered, the
        // same flag carries its manual intent to the recursive call.
        let manual = userInitiated || fmAdvancePendingUserInitiated
        if !fmAdvancePendingRefill { fmAdvancePendingUserInitiated = false }
        startPlaying(track, userInitiated: manual)
        // A remembered extra "next" lands now when songs remain;
        // when none do, the top-up below carries it.
        if fmAdvancePendingRefill, !fmUpcoming.isEmpty {
            fmAdvancePendingCount -= 1
            let rememberedManual = fmAdvancePendingUserInitiated
            if fmAdvancePendingCount == 0 { fmAdvancePendingUserInitiated = false }
            await fmAdvance(userInitiated: rememberedManual)
            return
        }
        if fmUpcoming.isEmpty, !fmRefillInFlight {
            fmRefillInFlight = true
            let generation = resolveGeneration
            let sceneID = qqFMSceneID
            let more = try? await NeteaseAPI.personalFM()
            fmRefillInFlight = false
            // A scene switch during the top-up must not let the old
            // scene's songs into the new one; the generation check
            // alone misses it when no song started meanwhile.
            if let more, isFMMode, fmLoadID == nil, generation == resolveGeneration,
               qqFMSceneID == sceneID {
                // Never queue the playing song (or a copy of one
                // already queued) as its own next song.
                fmUpcoming.append(contentsOf: PersonalFMPlan.fresh(
                    more, currentID: currentTrack?.id, upcoming: fmUpcoming))
            }
            if fmAdvancePendingRefill {
                fmAdvancePendingCount -= 1
                let rememberedManual = fmAdvancePendingUserInitiated
                if fmAdvancePendingCount == 0 { fmAdvancePendingUserInitiated = false }
                if isFMMode { await fmAdvance(userInitiated: rememberedManual) }
            }
        }
    }

    // MARK: - Advancing

    /// A failure skip with nowhere to skip to: keep the failure's
    /// own cause in the terminal toast, not just the dead end.
    private func showNoNextAfterFailure() {
        if let lastFailureMessage {
            ToastCenter.shared.show(String(localized: "\(lastFailureMessage)，没有下一首可跳过，点播放重试"))
        } else {
            ToastCenter.shared.show(String(localized: "没有下一首可跳过，点播放重试"))
        }
    }

    private func advanceToNext(userInitiated: Bool) {
        // A manual skip is a fresh start: a leftover failure-advance
        // flag must not make the next song inherit the streak.
        if userInitiated { advancingAfterFailure = false }
        if pendingQishuiScene != nil { cancelQishuiFeedLoad() }
        let step = PlaybackAdvancePlan.next(
            queueCount: activeQueue.count, currentIndex: currentIndex,
            hasPlayNext: !playNextList.isEmpty, isFM: isFMMode,
            offlineHasCandidates: usesOfflineQueue && !nextCandidates().isEmpty,
            repeatMode: repeatMode, qishuiFeed: source.qishuiFeed,
            isLoadingQishuiFeed: isLoadingQishuiFeed,
            appendExpected: queueAppendExpected)
        switch step {
        case .offline:
            if offlineScan != nil {
                if userInitiated {
                    offlineAdvancePendingCount = min(offlineAdvancePendingCount + 1, 20)
                }
                return
            }
            pendingAutoAdvance = !userInitiated
            advanceOffline(userInitiated: userInitiated)
        case .personalFM:
            Task { await fmAdvance(extraAdvanceIfLoading: userInitiated, userInitiated: userInitiated) }
        case .playNext:
            if userInitiated, let head = playNextList.first, !canStartPlaying(head) {
                // Skip the unplayable insert instead of stranding
                // every swipe on the current song.
                playNextList.removeFirst()
                ToastCenter.shared.show("请先切换到歌曲所属的音乐平台")
                advanceToNext(userInitiated: true)
                return
            }
            let track = playNextList.removeFirst()
            recordPlayNextHistory(for: track)
            pendingAutoAdvance = !userInitiated
            startPlaying(track, userInitiated: userInitiated)
        case .queue(let idx):
            // Repeat-all + shuffle wrapping past the tail starts a
            // new cycle: re-shuffle instead of replaying the same
            // order every lap, keeping the song that just finished
            // out of the head slot. The new head is what the
            // provider check must judge; a rejected head leaves the
            // old order untouched.
            let wrapsCycle = idx == 0 && shuffleEnabled && repeatMode == .all
                && activeQueue.count > 1 && currentIndex == activeQueue.count - 1
            let newCycle = wrapsCycle
                ? PlaybackQueuePlan.reshuffledCycle(
                    shuffledQueue, avoidingFirstID: currentTrack?.id,
                    seed: nextShuffleCycleSeed)
                : nil
            let target = newCycle?.first ?? activeQueue[idx]
            if userInitiated, !canStartPlaying(target) {
                // Land on the next playable row instead of
                // refusing every swipe while playable songs sit
                // behind a wrong-provider one.
                if newCycle == nil,
                   let playable = (idx..<activeQueue.count).first(where: {
                       canStartPlaying(activeQueue[$0]) }) {
                    currentIndex = playable
                    pendingAutoAdvance = false
                    startPlaying(activeQueue[playable], userInitiated: true)
                    prefetchQishuiContinuationIfNeeded()
                    return
                }
                ToastCenter.shared.show("请先切换到歌曲所属的音乐平台")
                return
            }
            // A manual next that wraps onto the very row already
            // playing (a one-song repeat-all queue) restarted the
            // same song from 0:00; `previous()` already refuses
            // that wrap. A duplicate occurrence elsewhere in the
            // queue is a different row and still plays. A natural
            // EOF keeps looping the one song, as repeat-all asks.
            // The drained flag stays armed so a mode refill
            // landing afterwards still advances.
            if userInitiated, idx == currentIndex, target.id == currentTrack?.id {
                queueDrainedAwaitingAppend = true
                queueDrainedManualAdvance = true
                queueDrainedAdvanceCount = min(queueDrainedAdvanceCount + 1, 20)
                ToastCenter.shared.show(queueAppendExpected
                    ? String(localized: "正在为你补歌，稍等一下")
                    : String(localized: "已经是最后一首了"))
                return
            }
            if let newCycle {
                shuffledQueue = newCycle
                shuffleCycleCount &+= 1
            }
            currentIndex = idx
            pendingAutoAdvance = !userInitiated
            startPlaying(target, userInitiated: userInitiated)
            prefetchQishuiContinuationIfNeeded()
        case .loadMoreQishui(let feed):
            loadMoreQishui(feed, userInitiated: userInitiated)
        case .endOfQueue:
            // Remember the want for a next song: a mode refill
            // landing after this point appends and resumes
            // instead of stranding playback at the old tail.
            // Pause/seek/replay clear it (see the flag).
            queueDrainedAwaitingAppend = true
            if userInitiated { queueDrainedManualAdvance = true; queueDrainedAdvanceCount = min(queueDrainedAdvanceCount + 1, 20) }
            if userInitiated {
                // A mode refill is on its way; "last song" would
                // tell the listener the endless queue ended.
                ToastCenter.shared.show(queueAppendExpected
                    ? String(localized: "正在为你补歌，稍等一下")
                    : String(localized: "已经是最后一首了"))
            } else {
                // A failure skip that lands here has nowhere to skip
                // to: the failure toast alone left a silent pause at
                // 0:00 once it faded, indistinguishable from a manual
                // pause. Name the stop and the retry. A natural EOF
                // at the tail stays silent, as before.
                let afterFailure = advancingAfterFailure
                isPlaying = false
                isBuffering = false
                advancingAfterFailure = false
                endAutoAdvanceBackgroundTask()
                NowPlayingManager.shared.updateElapsed(progress, rate: 0)
                persistState()
                if afterFailure {
                    showNoNextAfterFailure()
                }
            }
        case .waitForQishui:
            // A background refill is running; the advance lands when
            // the batch does instead of being swallowed. Automatic
            // advances (EOF, failure skip) count too: remembering
            // only the user's left a dead, still-"playing" tail song
            // when the batch arrived.
            if !pendingUserAdvance || userInitiated {
                pendingAdvanceUserInitiated = userInitiated
            }
            pendingAdvanceCount = min(pendingAdvanceCount + 1, 20)
        case .idle:
            // No queue to advance through. Only clearing the flag
            // left `isPlaying` true over a cleared engine: a pause
            // icon at 0:00 with nothing loading and no way on but
            // tapping pause first. Settle stopped and say why when
            // a failure (or the listener's own next) landed here.
            let afterFailure = advancingAfterFailure
            advancingAfterFailure = false
            // A live item the listener just pressed next on keeps
            // playing; only a dead end (failure, EOF, nothing
            // loaded) settles stopped.
            if afterFailure || !engine.hasCurrentItem || engine.endedNaturally {
                isPlaying = false
                isBuffering = false
                endAutoAdvanceBackgroundTask()
                NowPlayingManager.shared.updateElapsed(progress, rate: 0)
                persistState()
            }
            if afterFailure {
                showNoNextAfterFailure()
            } else if userInitiated {
                ToastCenter.shared.show(String(localized: "已经是最后一首了"))
            }
        }
    }

    /// Near the tail of an endless scene queue, fetch the next batch in
    /// the background so next/auto-advance never waits or hits an end.
    private func prefetchQishuiContinuationIfNeeded() {
        guard let feed = source.qishuiFeed, feed.isScene, !isLoadingQishuiFeed,
              pendingQishuiScene == nil, playNextList.isEmpty,
              Date() >= qishuiRefillNotBefore,
              activeQueue.count - currentIndex <= 4 else { return }
        loadMoreQishui(feed, userInitiated: false, background: true)
    }

    /// Append tracks to the tail of the queue without disturbing
    /// playback (scene-mode continuation). Shuffle order gets the
    /// same tail so the appended songs are reachable either way.
    func appendToQueue(_ tracks: [Track]) {
        guard !tracks.isEmpty else { return }
        // Drained at the old tail (EOF/failure/manual next with
        // nowhere to go) and still waiting: the append is the
        // next song playback already asked for. A paused or
        // repeat-one tail never sets the flag, and pause/seek
        // clear it, so this cannot autoplay over a stop the
        // listener chose. A manual swipe at the tail sets it
        // while the tail song is still playing: that swipe is
        // remembered intent, so the append advances at once
        // instead of leaving the listener on the song they
        // already swiped away from until it ends. An insert
        // interlude that drained over the tail resumes the same
        // way: currentIndex still points at the interrupted row.
        let resume = queueDrainedAwaitingAppend && !isFMMode
            && currentIndex >= 0 && currentIndex == activeQueue.count - 1
            && (queueDrainedManualAdvance
                || (repeatMode != .one && playNextList.isEmpty
                    && trackResolution == nil))
        queue.append(contentsOf: tracks)
        if shuffleEnabled { shuffledQueue.append(contentsOf: tracks) }
        persistState()
        if resume {
            let advances = max(queueDrainedAdvanceCount, 1)
            let manual = queueDrainedManualAdvance
            queueDrainedAwaitingAppend = false
            for _ in 0..<advances {
                let before = rememberedAdvanceSnapshot
                advanceToNext(userInitiated: manual)
                if !RememberedAdvancePlan.advanceWasConsumed(
                    before: before, after: rememberedAdvanceSnapshot) { break }
            }
        }
    }

    /// One armed retry after a refill backoff. Seek, pause and
    /// track changes rotate `qishuiAdvanceRetryID`, voiding it.
    private func scheduleQishuiAdvanceRetry(delay: TimeInterval, userInitiated: Bool) {
        let retryID = UUID()
        qishuiAdvanceRetryID = retryID
        let feedAtSchedule = source.qishuiFeed
        Task { @MainActor [weak self] in
            try? await Task.sleep(for: .seconds(delay))
            guard let self, self.qishuiAdvanceRetryID == retryID,
                  let feed = self.source.qishuiFeed,
                  feed == feedAtSchedule else { return }
            self.loadMoreQishui(feed, userInitiated: userInitiated)
        }
    }

    private func loadMoreQishui(_ state: QishuiFeedState, userInitiated: Bool, background: Bool = false) {
        // The backoff bound only background refills: a foreground
        // advance at the tail retried immediately on every press,
        // hammering a failing feed. Defer it like the remembered
        // advance instead -- spinner up, retry when the backoff ends.
        if !background {
            let remaining = qishuiRefillNotBefore.timeIntervalSinceNow
            if remaining > 0 {
                let rememberedAdvances = pendingAdvanceCount
                pause()
                pendingAdvanceCount = rememberedAdvances
                qishuiFeedDrained = true
                isLoadingQishuiFeed = true
                qishuiBackgroundLoad = false
                qishuiAdvanceOwedByLoad = true
                pendingAdvanceUserInitiated = userInitiated
                scheduleQishuiAdvanceRetry(delay: remaining, userInitiated: userInitiated)
                return
            }
        }
        // A fresh load supersedes any armed backoff retry.
        qishuiAdvanceRetryID = UUID()
        if !background {
            // Servicing pause: extras remembered during the wait
            // (and a backoff-owed advance) belong to this load.
            let rememberedAdvances = pendingAdvanceCount
            let rememberedOwed = qishuiAdvanceOwedByLoad
            pause()
            pendingAdvanceCount = rememberedAdvances
            qishuiAdvanceOwedByLoad = rememberedOwed
        }
        qishuiFeedDrained = !background
        isLoadingQishuiFeed = true
        qishuiBackgroundLoad = background
        qishuiContinuation.record(currentTrack, position: progress)
        let excluded = PlaybackAdvancePlan.qishuiExclusions(
            queue: queue, playNext: playNextList, current: currentTrack)
        let loadID = UUID()
        qishuiFeedLoadID = loadID
        qishuiContinuation.load(state, excluding: excluded) { [weak self] result in
            guard let self, self.qishuiFeedLoadID == loadID else { return }
            self.qishuiFeedLoadID = nil
            // The listener moved to another source while this
            // refill was in flight: its batch, toast and terminal
            // settle all belong to a queue that is gone.
            guard self.source.qishuiFeed == state else {
                self.isLoadingQishuiFeed = false
                self.qishuiBackgroundLoad = false
                self.pendingAdvanceCount = 0
                self.qishuiAdvanceOwedByLoad = false
                return
            }
            self.isLoadingQishuiFeed = false
            self.qishuiBackgroundLoad = false
            let pendingAdvance = self.pendingUserAdvance || self.qishuiAdvanceOwedByLoad
            let pendingExtras = self.pendingAdvanceCount
            let pendingUserInitiated = self.pendingAdvanceUserInitiated
            self.pendingAdvanceCount = 0
            self.qishuiAdvanceOwedByLoad = false
            let message: String
            switch result {
            case .success(let batch):
                self.qishuiRefillFailures = 0
                self.source = self.source.withQishuiFeed(batch.state)
                let tracks = batch.tracks
                if !tracks.isEmpty {
                    self.queue.append(contentsOf: tracks)
                    if self.shuffleEnabled { self.shuffledQueue.append(contentsOf: tracks) }
                    if !background || pendingAdvance {
                        // Every remembered advance lands, not just
                        // the first: extras queued during the refill
                        // each skip one more song. Stop when an
                        // advance does not change the track (it was
                        // remembered by the next refill instead).
                        var advancesLeft = background ? pendingExtras : pendingExtras + 1
                        while advancesLeft > 0 {
                            advancesLeft -= 1
                            let before = self.rememberedAdvanceSnapshot
                            self.advanceToNext(userInitiated: userInitiated || pendingUserInitiated)
                            if !RememberedAdvancePlan.advanceWasConsumed(
                                before: before, after: self.rememberedAdvanceSnapshot) {
                                break
                            }
                        }
                    }
                    return
                }
                if background, !pendingAdvance { return }
                message = String(localized: "汽水暂时没有新的推荐歌曲")
            case .failure(let error):
                // Background failures back off exponentially instead
                // of re-firing on every queue change near the tail.
                self.qishuiRefillFailures += 1
                let delay = min(60.0, 5.0 * pow(2.0, Double(self.qishuiRefillFailures - 1)))
                self.qishuiRefillNotBefore = Date().addingTimeInterval(delay)
                if background, !pendingAdvance { return }
                if pendingAdvance {
                    // Someone is waiting at the tail: one foreground
                    // retry after the backoff, not silence. The retry
                    // is void if the listener meanwhile seeks, pauses
                    // or changes track/queue (each rotates the ID),
                    // and it must still be the same feed.
                    self.scheduleQishuiAdvanceRetry(delay: delay, userInitiated: pendingUserInitiated)
                    return
                }
                message = error.localizedDescription
            }
            // Terminal: no advance is coming, so a failure streak
            // must not carry into the next manual start.
            self.advancingAfterFailure = false
            // A song the listener skipped into is still resolving:
            // the engine is itemless only because its install has
            // not landed yet. Settling stopped here flipped
            // `isPlaying` under that install and the song loaded
            // paused at 0:00. The refill outcome is moot for a
            // song already chosen; stay silent.
            if self.trackResolution != nil {
                self.persistState()
                return
            }
            // A background batch that a failure skip (or EOF) was
            // waiting on never paused anything: without this the
            // player stayed "playing" over a cleared/ended engine
            // at 0:00 after the toast faded. A live item the
            // listener pressed next on keeps playing to its end.
            if !self.engine.hasCurrentItem || self.engine.endedNaturally {
                self.isPlaying = false
                self.isBuffering = false
                self.endAutoAdvanceBackgroundTask()
                NowPlayingManager.shared.updateElapsed(self.progress, rate: 0)
            }
            self.persistState()
            ToastCenter.shared.show(message)
        }
    }

    private func handleItemEnded() {
        guard endedItemID != engine.itemID else { return }
        endedItemID = engine.itemID
        // A song that played to its end breaks any failure streak,
        // including short ones the clock's 5s check never saw.
        consecutiveFailures = 0
        scrobbleIfNeeded(completed: true)

        if sleepTimer.consumeEndOfCurrentTrack(trackID: currentTrack?.id) {
            progress = duration
            updateLyricsCursor(at: duration)
            pause()
            clearEngine()
            releaseCurrentPlaybackResources()
            return
        }

        guard isPlaying else {
            // EOF reached while paused (seek to the end, interruption at
            // the boundary): pressing play replays this same engine item,
            // so the EOF must not stay consumed or the replay would never
            // advance at its end.
            endedItemID = nil
            endOfTrackClock = nil
            return
        }

        if repeatMode == .one, !isFMMode {
            // Replaying the same engine item starts a new completion cycle.
            endedItemID = nil
            endOfTrackClock = nil
            scrobbled = false
            historySession = nil
            seek(to: 0)
            engine.play()
            isPlaying = true
            scrobbleStartIfNeeded()
            return
        }
        // On the lock screen the audio session ends at EOF and iOS is free to
        // suspend the app before the next track finishes resolving. Hold a
        // short background task until the next item actually starts playing.
        beginAutoAdvanceBackgroundTask()
        advanceToNext(userInitiated: false)
    }

    private func beginAutoAdvanceBackgroundTask() {
        #if os(iOS)
        guard autoAdvanceBackgroundTask == .invalid else { return }
        autoAdvanceBackgroundTask = UIApplication.shared.beginBackgroundTask(withName: "Next track") { [weak self] in
            MainActor.assumeIsolated { self?.endAutoAdvanceBackgroundTask() }
        }
        #endif
        // tvOS has no background-task assertion; the app stays
        // resident while audio plays, so the advance needs no hold.
    }

    private func endAutoAdvanceBackgroundTask() {
        #if os(iOS)
        guard autoAdvanceBackgroundTask != .invalid else { return }
        let task = autoAdvanceBackgroundTask
        autoAdvanceBackgroundTask = .invalid
        UIApplication.shared.endBackgroundTask(task)
        #endif
    }

    // MARK: - Source resolution

    /// - Parameter userInitiated: the listener chose this song
    ///   (tap, manual next/previous/jump, play after a failure
    ///   stop). A manual start is a fresh start for the failure
    ///   streak and bypasses the 60-second failure memory, so the
    ///   retry a failure toast promised actually re-resolves;
    ///   automatic starts (failure skip, EOF, feed/FM advance)
    ///   keep both, so dead queues still reach the streak stop.
    private func startPlaying(_ track: Track,
                              localLease: OfflinePlaybackLease? = nil, resumeAt: TimeInterval = 0,
                              userInitiated: Bool = false) {
        // Source-only tracks (found through custom-source search) carry no
        // platform account and may mix LX platforms; their audio resolves
        // through the unblock chain only.
        guard canStartPlaying(track) else {
            // An automatic advance onto a wrong-provider song must
            // keep skipping (counted, bounded) instead of stopping
            // dead with the caller already having consumed the queue
            // step / play-next entry / FM song. A manual tap just
            // toasts and leaves the current song alone.
            if pendingAutoAdvance || advancingAfterFailure {
                pendingAutoAdvance = false
                handleUnplayable(track, reason: "请先切换到歌曲所属的音乐平台")
            } else {
                ToastCenter.shared.show("请先切换到歌曲所属的音乐平台")
            }
            return
        }
        sleepTimer.trackDidChange(to: track.id)
        offlinePreviousPendingCount = 0
        fmLoadID = nil
        queueDrainedAwaitingAppend = false
        // A track change supersedes any remembered Qishui advance /
        // armed retry from the previous song's tail.
        pendingAdvanceCount = 0
        qishuiAdvanceOwedByLoad = false
        qishuiAdvanceRetryID = UUID()
        cancelQishuiFeedLoad()
        qishuiFeedDrained = false
        PlatformMusicAPI.shared.restore(track)
        offlineScan?.cancel()
        offlineScan = nil
        offlineScanID = UUID()
        offlineAdvancePendingCount = 0
        offlineIssue = nil
        currentWasAdvanced = pendingAutoAdvance
        pendingAutoAdvance = false
        scrobbleIfNeeded(completed: false)
        clearEngine()
        releaseCurrentPlaybackResources()
        currentTrack = track
        seekTargetDuringLoad = nil
        endedItemID = nil
        endOfTrackClock = nil
        warmAttempt = nil
        queuePrefetchWindowTrackID = nil
        queuePrefetchNextTrackID = nil
        // A song is starting: the speculative head fill yields
        // the link to it (whatever it already landed stays in
        // the cache and plays instantly; the playing queue's
        // own window takes over the songs after this one).
        headPrefetcher.update(nil)
        playbackAccountID = ImunServerAPI.isConfigured
            ? ImunServerAPI.shared.userID
            : AccountStore.shared.profile?.userId
        progress = resumeAt
        duration = track.duration
        reportingBitrate = nil
        servedQishuiQualityOption = nil
        servedQuality = nil
        unblockSource = nil
        // The badge belongs to the previous song until this one
        // resolves; keeping it labelled the new song with the old
        // stream's quality.
        audioQualityBadgeState = nil
        currentUnblockSourceID = nil
        attemptedUnblockSources.removeAll()
        lastStreamFailureReason = nil
        lastFailureMessage = nil
        isTrial = false
        lyrics = nil
        lyricsSource = LyricsSource.saved(for: track)
        resolvedLyricsSource = nil
        lyricsLoadFailed = false
        scrobbled = false
        historySession = nil
        isPlaying = true
        if interruptionActive {
            // A track change during a call records resume intent;
            // it is not playing yet.
            wasPlayingBeforeInterruption = true
            isPlaying = false
        }
        lyricsCursor.activeIndex = nil
        // Before the URL is even resolved: holds the bars still rather than
        // letting them fall back to the decorative animation for the moment it
        // takes to find out whether this source can be tapped.
        AudioSpectrum.shared.beginPreparing()
        resolveGeneration += 1
        let generation = resolveGeneration
        playbackIntentGeneration = generation
        pausedIntentStall = nil
        frozenClockStall = nil
        playedSeconds.reset()
        bufferingStall = nil
        localRecoverySpent = false
        if advancingAfterFailure, !userInitiated {
            // A failure skip keeps counting toward the streak stop.
            advancingAfterFailure = false
        } else {
            // Manual start, EOF advance, feed advance: fresh
            // streak. The manual case matters even with the flag
            // still set -- a sleep-timer/route pause or an
            // end-of-queue stop can leave it behind, and the
            // listener's next tap must not inherit the old streak
            // and stop after one more failure.
            advancingAfterFailure = false
            consecutiveFailures = 0
        }

        NowPlayingManager.shared.updateMetadata(for: track, duration: track.duration)
        persistState()

        trackResolution?.task.cancel()
        let resolution = Task {
            defer {
                if trackResolution?.generation == generation { trackResolution = nil }
            }
            await resolveAndLoad(track, generation: generation, localLease: localLease,
                                 resumeAt: resumeAt, bypassesFailureMemory: userInitiated)
        }
        trackResolution = (generation, resolution)
        Task {
            _ = await loadLyrics(for: track, generation: generation)
        }
        // Every route onto a song (jump, previous, failure skip),
        // not just advance, can land near a scene queue's tail.
        prefetchQishuiContinuationIfNeeded()
    }

    /// - Parameter skipsLocalCopies: set when the downloaded or cached copy
    ///   just failed to play, so the reload fetches the song again instead
    ///   of the same file.
    private func resolveAndLoad(_ track: Track, generation: Int,
                                localLease: OfflinePlaybackLease? = nil,
                                skipsLocalCopies: Bool = false,
                                resumeAt: TimeInterval = 0,
                                bypassesFailureMemory: Bool = false) async {
        let settings = SettingsManager.shared
        // Platform APIs only provide catalog metadata. Network playback is
        // resolved by the imported music sources below.
        let quality = settings.preferredPlaybackQuality.rawValue
        let cacheEnabled = SettingsManager.shared.enableAudioCache && !skipsLocalCopies

        // A downloaded copy beats the network, and is all there is without one.
        if !skipsLocalCopies, let lease = await acquireOfflineLease(for: track, generation: generation, reusing: localLease, preferredQuality: quality) {
            await playOfflineFile(lease, for: track, generation: generation, resumeAt: resumeAt)
            return
        }
        guard generation == resolveGeneration else { return }

        if cacheEnabled {
            do {
                if let retained = try await AudioCache.shared.entryAndRetain(
                    for: track.id,
                    requestedQuality: quality,
                    requiresServedQuality: MusicProviderContext.shared.current == .netease && !usesOfflineQueue
                ) {
                    let cached = retained.entry
                    let lease = retained.leaseID
                    guard generation == resolveGeneration else {
                        releaseAudioCacheLease(lease)
                        return
                    }
                    servedQuality = AudioQualityCheck.localLevel(url: cached.fileURL, reported: cached.metadata.servedQuality)
                    if case .unblock(let source) = cached.metadata.source {
                        unblockSource = source
                        externalQualityTitle = cachedQualityTitle(cached, track: track)
                        // The cache stores the winner's display name, not
                        // its id; only the custom source's name maps back
                        // unambiguously. Restoring it keeps quality
                        // switches and mid-play failures on the unblock
                        // path instead of falling back to the official one.
                        if source == AudioSourceID.custom.displayName {
                            currentUnblockSourceID = .custom
                        }
                    }
                    // A cached notice must not play either: evict it
                    // (else every play retries the same bad copy) and
                    // fall through to a fresh resolve.
                    let cachedResult = await installResolvedAsset(
                        AVURLAsset(url: cached.fileURL),
                        for: track,
                        generation: generation,
                        durationMS: nil,
                        cacheLease: lease,
                        resumeAt: resumeAt
                    )
                    if cachedResult == .rejected || cachedResult == .failed {
                        try? await AudioCache.shared.evict(trackID: track.id)
                        currentUnblockSourceID = nil
                        unblockSource = nil
                        externalQualityTitle = nil
                        servedQuality = nil
                    } else {
                        return
                    }
                }
            } catch {
                print("Audio cache lookup failed: \(error)")
            }
        }

        // Without a network, the cache is the last place to look.
        if usesOfflineQueue {
            if cacheEnabled, await loadFallbackCache(for: track, generation: generation, resumeAt: resumeAt) { return }
            guard generation == resolveGeneration else { return }
            unavailableOffline(track, generation: generation)
            return
        }

        // Platform APIs provide catalog metadata only. Every network stream,
        // including NetEase/VIP and Qishui tracks, comes from the music source.
        if await resolveAndLoadUnblocked(track, generation: generation, resumeAt: resumeAt,
                                         bypassesFailureMemory: bypassesFailureMemory) { return }
        guard generation == resolveGeneration else { return }
        if cacheEnabled, await loadFallbackCache(for: track, generation: generation, resumeAt: resumeAt) { return }
        guard generation == resolveGeneration else { return }
        // The server resolve is the only resolution there is; its
        // failure reason (not found, logged out, timeout) is the
        // one the toast names.
        let reason = CustomUnblockSource.takeLastFailureReason(forTitle: track.name)
        handleUnplayable(track, reason: reason)
    }

    private func resolveAndLoadUnblocked(
        _ track: Track,
        generation: Int,
        requiresActivePlayback: Bool = false,
        resumeAt: TimeInterval = 0,
        bypassesFailureMemory: Bool = false
    ) async -> Bool {
        // An interruption with resume intent is still active
        // playback: a failure retry that started before the call
        // must land paused-ready, not be discarded into a skip
        // chain during the call. A listener pause clears the
        // intent, so it still stops the retry.
        let wantsPlayback = isPlaying
            || (interruptionActive && wasPlayingBeforeInterruption)
        guard generation == resolveGeneration,
              !requiresActivePlayback || wantsPlayback
        else { return false }

        // A winner whose stream turns out to be a spoken notice or
        // fails to load is excluded and the race re-runs once without
        // it, instead of handing the song to handleUnplayable while
        // other sources were never tried.
        for _ in 0..<2 {
            let resolution = await UnblockResolver.resolveMusicSource(
                track,
                quality: SettingsManager.shared.preferredPlaybackQuality,
                excluding: attemptedUnblockSources,
                purpose: .playback,
                bypassesFailureMemory: bypassesFailureMemory
            )
            // Generation first: a late answer for a song the
            // listener already skipped must not write into the
            // new song's state. Unioning attempted sources before
            // this guard excluded the server source from the new
            // song's own resolve (instant causeless failure), or
            // from its one re-resolve after a dead address.
            guard generation == resolveGeneration else { return false }
            attemptedUnblockSources.formUnion(resolution.attemptedSources)
            guard let unblocked = resolution.source else { return false }
            let stillWantsPlayback = isPlaying
                || (interruptionActive && wasPlayingBeforeInterruption)
            guard !requiresActivePlayback || stillWantsPlayback
            else { return false }

            currentUnblockSourceID = unblocked.id
            unblockSource = unblocked.displayName
            externalQualityTitle = unblocked.title
            externalBitrate = unblocked.bitrate
            reportingBitrate = unblocked.bitrate.map { $0 / 1000 }
            servedQishuiQualityOption = nil
            servedQuality = unblocked.quality?.rawValue
            isTrial = false

            let loadResult = await loadResolvedURL(
                track,
                url: unblocked.url,
                durationMS: nil,
                generation: generation,
                resumeAt: resumeAt
            )
            if case .loaded = loadResult {
                lastStreamFailureReason = nil
                return true
            }
            guard loadResult == .rejected || loadResult == .failed,
                  generation == resolveGeneration else { return false }
            // The address resolved but would not play (dead CDN
            // link, load timeout, spoken notice): name that in the
            // failure toast instead of a causeless 无法播放. The
            // excluded re-resolve below records no reason of its
            // own (the only source is excluded), so this survives
            // to `handleUnplayable`.
            lastStreamFailureReason = loadResult == .rejected
                ? "返回的不是完整歌曲" : "播放地址失效或加载超时"
            attemptedUnblockSources.insert(unblocked.id)
            currentUnblockSourceID = nil
            unblockSource = nil
            externalQualityTitle = nil
            servedQuality = nil
        }
        return false
    }

    private func handleUnplayable(_ track: Track, reason explicitReason: String? = nil) {
        // Callers that only know the resolve failed still get the
        // recorded reason (not found / no sources / logged out)
        // instead of a generic toast.
        let reason = explicitReason
            ?? CustomUnblockSource.takeLastFailureReason(forTitle: track.name)
            ?? lastStreamFailureReason
            ?? track.playability(privilege: nil,
                                       isLoggedIn: AccountStore.shared.isLoggedIn,
                                       vipType: AccountStore.shared.vipType).reason
        // Logged out, every network track fails the same way:
        // stop on this song and point at login instead of
        // skip-chaining through the queue five toasts at a time.
        // Local copies never reach here, so offline playback is
        // unaffected; after login the same tap resolves normally.
        if reason == "请先登录 imun 账号" {
            consecutiveFailures = 0
            advancingAfterFailure = false
            isPlaying = false
            isBuffering = false
            clearEngine()
            releaseCurrentPlaybackResources()
            endAutoAdvanceBackgroundTask()
            NowPlayingManager.shared.updateElapsed(progress, rate: 0)
            ToastCenter.shared.show("请先登录 imun 账号后播放")
            return
        }
        consecutiveFailures += 1
        let failure = String(localized: "《\(track.name)》无法播放\(reason.map { "：\($0)" } ?? "")")
        // Every ending is named: skipping, stopping at the streak
        // bound, or stopping because playback intent is off. The
        // old single toast read the same for all three, and the
        // terminal ones left a silent pause at 0:00 once it faded.
        // Terminal stops clear the engine, so the play button
        // re-resolves this song (`togglePlayPause` restarts a
        // track with no engine item) — that is the retry the
        // toast points at.
        switch PlaybackFailurePlan.action(
            consecutiveFailures: consecutiveFailures,
            wantsPlayback: isPlaying || (interruptionActive && wasPlayingBeforeInterruption)) {
        case .skipToNext:
            ToastCenter.shared.show(String(localized: "\(failure)，已自动跳过"))
            lastFailureMessage = failure
            advancingAfterFailure = true
            advanceToNext(userInitiated: false)
        case .stopAfterStreak:
            isPlaying = false
            isBuffering = false
            advancingAfterFailure = false
            clearEngine()
            releaseCurrentPlaybackResources()
            endAutoAdvanceBackgroundTask()
            NowPlayingManager.shared.updateElapsed(progress, rate: 0)
            persistState()
            ToastCenter.shared.show(String(localized: "\(failure)，连续多首无法播放已停止，点播放重试"))
        case .stopRetryable:
            isPlaying = false
            isBuffering = false
            advancingAfterFailure = false
            clearEngine()
            releaseCurrentPlaybackResources()
            endAutoAdvanceBackgroundTask()
            NowPlayingManager.shared.updateElapsed(progress, rate: 0)
            persistState()
            ToastCenter.shared.show(String(localized: "\(failure)，点播放重试"))
        }
    }

    private func loadResolvedURL(
        _ track: Track,
        url: URL,
        durationMS: Int?,
        generation: Int,
        resumeAt: TimeInterval = 0
    ) async -> ResolvedURLLoadResult {
        // Skip a CDN host that just failed to connect (see NeteaseCDNHost).
        let remote = url.isFileURL ? url : NeteaseCDNHost.preferred(for: url)

        return await installResolvedAsset(
            AVURLAsset(url: remote), for: track, generation: generation,
            durationMS: durationMS, remoteURL: remote.isFileURL ? nil : remote, resumeAt: resumeAt
        )
    }

    private func loadFallbackCache(
        for track: Track,
        generation: Int,
        resumeAt: TimeInterval = 0
    ) async -> Bool {
        do {
            guard let retained = try await AudioCache.shared.fallbackEntryAndRetain(for: track.id) else { return false }
            let cached = retained.entry
            let lease = retained.leaseID
            guard generation == resolveGeneration else {
                releaseAudioCacheLease(lease)
                return true
            }
            servedQuality = AudioQualityCheck.localLevel(url: cached.fileURL, reported: cached.metadata.servedQuality)
            servedQishuiQualityOption = nil
            if case .unblock(let source) = cached.metadata.source {
                unblockSource = source
                externalQualityTitle = cachedQualityTitle(cached, track: track)
                // Same display-name mapping as the cache hit above: only
                // the custom source's name maps back to an id.
                if source == AudioSourceID.custom.displayName {
                    currentUnblockSourceID = .custom
                }
            }
            let result = await installResolvedAsset(
                AVURLAsset(url: cached.fileURL),
                for: track,
                generation: generation,
                durationMS: nil,
                cacheLease: lease,
                resumeAt: resumeAt
            )
            if result == .rejected || result == .failed {
                try? await AudioCache.shared.evict(trackID: track.id)
                currentUnblockSourceID = nil
                unblockSource = nil
                externalQualityTitle = nil
                servedQuality = nil
                return false
            }
            return result == .loaded
        } catch {
            print("Audio cache fallback lookup failed: \(error)")
            return false
        }
    }

    /// The bitrate the source reported when the file was cached; only older
    /// entries without one fall back to measuring the file.
    private func cachedQualityTitle(_ cached: AudioCacheEntry, track: Track) -> String? {
        servedQuality.flatMap(AudioQuality.init(rawValue:)).map { quality in
            if let bitrate = cached.metadata.servedBitrate {
                return AudioQualityOption.unifiedTitle(quality: quality, bitrate: Double(bitrate))
            }
            return AudioQualityOption.unifiedLocal(url: cached.fileURL, quality: quality, duration: track.duration).title
        }
    }

    private func installResolvedAsset(
        _ asset: AVURLAsset,
        for track: Track,
        generation: Int,
        durationMS: Int?,
        remoteURL: URL? = nil,
        cacheLease: UUID? = nil,
        offlineLease: OfflinePlaybackLease? = nil,
        resumeAt: TimeInterval = 0,
        writesStreamCache: Bool = true
    ) async -> ResolvedURLLoadResult {
        guard generation == resolveGeneration else {
            if let cacheLease { releaseAudioCacheLease(cacheLease) }
            if let offlineLease { Task { try? await OfflineStore.shared.release(offlineLease) } }
            return .superseded
        }
        // A resolved address is not always the song: a restricted track
        // can come back as a few seconds of spoken copyright notice
        // ("only plays in the Kugou player"), and the probe cannot always
        // tell -- it passes an address through when it cannot measure a
        // bitrate. Measure the asset itself before anything plays: a real
        // song is minutes long, a notice is seconds. Anything that cannot
        // be measured, and any trial preview, plays as before. The same
        // single asset load also answers the deck's output format, so
        // the two metadata fetches no longer stack serially (1.5s + 2s
        // of caps, two CDN round trips) in front of first sound.
        // The stream-cache writer's session setup (settings +
        // cache actor) overlaps the probe instead of queueing
        // behind it; a rejected/superseded install cancels it,
        // which discards its session.
        // Snapshot the main-actor state before the async lets: the
        // && autoclosure on the writer condition does not inherit
        // this function's isolation, so reading enableAudioCache /
        // isTrial inside it is a compile error.
        let trialSnapshot = isTrial
        let shouldWriteStreamCache = writesStreamCache && remoteURL != nil
            && SettingsManager.shared.enableAudioCache && !trialSnapshot
        let requestedQualitySnapshot = SettingsManager.shared.preferredPlaybackQuality.rawValue
        let servedQualitySnapshot = servedQuality
        let unblockSourceSnapshot = unblockSource
        let externalBitrateSnapshot = externalBitrate
        let offlineScopeSnapshot = AccountStore.shared.offlineScope
        async let probeResult = AudioPlaybackFormat.probe(
            from: asset.url,
            needsDuration: !trialSnapshot && track.durationMS > 60_000)
        async let writerResult: StreamingAudioCacheWriter? =
            shouldWriteStreamCache
            ? await StreamingAudioCacheWriter.make(
                url: remoteURL!, track: track,
                // Always the requested (preferred) tier as the key:
                // writing the served tier under always-highest made
                // the entry invisible to the jymaster read key.
                requestedQuality: requestedQualitySnapshot,
                servedQuality: servedQualitySnapshot,
                source: unblockSourceSnapshot.map(AudioCacheSource.unblock) ?? .netease,
                servedBitrate: unblockSourceSnapshot == nil ? nil : externalBitrateSnapshot,
                scope: offlineScopeSnapshot)
            : nil
        let probe = await probeResult
        guard generation == resolveGeneration, !Task.isCancelled else {
            (await writerResult)?.cancel()
            if let cacheLease { releaseAudioCacheLease(cacheLease) }
            if let offlineLease { Task { try? await OfflineStore.shared.release(offlineLease) } }
            return .superseded
        }
        if probe.durationSeconds >= 0, probe.durationSeconds < 15 {
            (await writerResult)?.cancel()
            if let cacheLease { releaseAudioCacheLease(cacheLease) }
            if let offlineLease { Task { try? await OfflineStore.shared.release(offlineLease) } }
            return .rejected
        }
        clearEngine()
        releaseCurrentPlaybackResources()
        audioCacheLease = cacheLease
        offlinePlaybackLease = offlineLease
        let installationID = engineInstallationID
        let sourceID = currentUnblockSourceID
        if writesStreamCache, remoteURL != nil,
           SettingsManager.shared.enableAudioCache, !isTrial {
            let writer = await writerResult
            guard generation == resolveGeneration, installationID == engineInstallationID else {
                writer?.cancel()
                return .superseded
            }
            streamCache = writer
            engine.httpDataSink = writer.map { writer in { chunk in writer.receive(chunk) } }
        } else {
            (await writerResult)?.cancel()
        }
        engine.sampleSink = AudioSpectrum.shared.makeStreamingSink()
        engine.onStateChanged = { [weak self] in
            guard let self, generation == self.resolveGeneration, installationID == self.engineInstallationID else { return }
            self.isBuffering = self.engine.state == .loading
            if self.engine.state == .playing { self.endAutoAdvanceBackgroundTask() }
            self.updateLyricsCursor(at: self.livePlaybackTime)
            NowPlayingManager.shared.updateElapsed(self.livePlaybackTime, rate: Double(self.engine.rate))
        }
        engine.onSeekCompleted = { [weak self] in
            guard let self, installationID == self.engineInstallationID else { return }
            self.finishSeek()
        }
        engine.onEnded = { [weak self] in
            guard let self, generation == self.resolveGeneration, installationID == self.engineInstallationID else { return }
            self.progress = self.engine.currentPlaybackTime ?? self.duration
            self.handleItemEnded()
        }
        engine.onFailure = { [weak self] error in
            // Leave the delegate stack before replacing/discarding its player.
            Task { @MainActor in
                guard let self, generation == self.resolveGeneration, installationID == self.engineInstallationID else { return }
                // A quality replacement owns its rollback. It must not trigger
                // the ordinary failure path that may advance to another song.
                guard !self.isReplacingQualityStream else { return }
                if let sourceID {
                    self.handleUnblockItemFailure(track: track, generation: generation, sourceID: sourceID)
                } else {
                    self.handleItemFailure(track: track, generation: generation, remoteURL: remoteURL,
                                           durationMS: durationMS, error: error)
                }
            }
        }
        if let durationMS, durationMS > 0 {
            duration = TimeInterval(durationMS) / 1000
            NowPlayingManager.shared.updateMetadata(for: track, duration: duration)
        }
        let length = durationMS.map { TimeInterval($0) / 1000 } ?? duration
        let wantedPosition = seekTargetDuringLoad?.generation == generation
            ? seekTargetDuringLoad!.target : resumeAt
        // Cleared only once an install actually loads (below): a
        // failed/rejected install retries within the same generation
        // and must still land on the seek target, not resumeAt.
        let initialPosition = max(0, length > 0.1 ? min(wantedPosition, length - 0.1) : wantedPosition)
        zzTrace("install start=\(initialPosition) resumeAt=\(resumeAt) file=\(asset.url.isFileURL) ext=\(asset.url.pathExtension)")
        // Remote streams get a deep buffer whatever tier was
        // served (an unknown tier used to fall to the 8s floor
        // even when the bytes were lossless): a CDN that bursts
        // then throttles to near the bitrate drains a shallow
        // cushion between underruns, and the prefetch fill
        // shares the link once it opens. 20s (30s lossless) of
        // decoded audio is ~8-12MB of ring buffer. Local files
        // cannot underrun on the network and keep the floor;
        // the deck reads >8 as remote for its start cushion.
        let extendedBuffer = !asset.url.isFileURL
            && ["lossless", "hires", "jyeffect", "sky", "jymaster"].contains(servedQuality ?? "")
        let bufferDuration: TimeInterval = asset.url.isFileURL ? 8 : (extendedBuffer ? 30 : 20)
        // Autoplay follows the intent recorded for this generation,
        // not the live `isPlaying` flag: an unrelated asynchronous
        // callback flipping the flag during the resolve/install
        // window used to load the song paused at 0:00. A real pause
        // cancels the resolution and bumps the generation, so it
        // never reaches here; an interruption still suppresses
        // audio into the call, and its end handler plays the item.
        let wantsPlayback = (isPlaying || playbackIntentGeneration == generation)
            && !interruptionActive
        let loaded = await engine.load(asset.url, identifier: track.id, startAt: initialPosition,
                                       autoplay: wantsPlayback, bufferDuration: bufferDuration,
                                       probedFormat: .some(probe.format))
        guard generation == resolveGeneration, installationID == engineInstallationID else { return .superseded }
        if !loaded {
            // Single failure path: release what this install took
            // (stream cache writer, leases) and let the caller
            // decide — evict, exclude the source, re-resolve, or
            // handleUnplayable. The deck will not also delegate.
            clearEngine()
            releaseCurrentPlaybackResources()
            isBuffering = false
            return .failed
        }
        if loaded {
            if seekTargetDuringLoad?.generation == generation { seekTargetDuringLoad = nil }
            if track.platformSong?.source == .qishui, asset.url.isFileURL,
               let option = AudioQualityOption.qishuiLocal(url: asset.url, level: servedQuality, duration: duration) {
                servedQishuiQualityOption = option
            }
            progress = livePlaybackTime
            updateLyricsCursor(at: progress)
            lyricsCursor.seekRevision &+= 1
            // Reconcile intent with the deck: a load that settled
            // paused while this generation still wants playback
            // (intent flipped mid-window, resume refused by the
            // deck) gets its play here instead of freezing at
            // 0:00 with a pause icon and no one left to press it.
            if wantsPlayback, engine.state == .paused {
                engine.play()
            }
            if wantsPlayback, engine.state == .playing || engine.state == .loading {
                isPlaying = true
            }
            if isPlaying { scrobbleStartIfNeeded() }
            zzTrace("install loaded t=\(String(describing: engine.currentPlaybackTime)) progress=\(progress) wants=\(wantsPlayback) state=\(engine.state)")
        }
        return .loaded
    }

    /// A mid-play stream failure whose fresh-address retry also
    /// failed: a local copy (song cache, then a download at any
    /// tier) resumes the song before it is counted and skipped.
    /// The initial resolve already fell back to the cache, but
    /// the mid-play retry paths went straight to
    /// `handleUnplayable` -- network gone mid-song skipped a song
    /// that was sitting on the device. Once per song start: a
    /// local copy that loads but dies at the same point must not
    /// loop recovery. Returns true when the outcome is handled
    /// here (playing, or `playOfflineFile`'s own failure path).
    private func recoverFromLocalCopy(track: Track, generation: Int,
                                      resumeAt: TimeInterval) async -> Bool {
        // No playback-intent gate: a local copy loaded while
        // paused/interrupted simply stays paused on its engine
        // item (install autoplay follows intent), ready for the
        // play button or the interruption end.
        guard generation == resolveGeneration, !localRecoverySpent
        else { return false }
        localRecoverySpent = true
        isBuffering = true
        if SettingsManager.shared.enableAudioCache,
           await loadFallbackCache(for: track, generation: generation, resumeAt: resumeAt) {
            return true
        }
        guard generation == resolveGeneration else { return true }
        if let lease = await acquireOfflineLease(for: track, generation: generation,
                                                 anyQuality: true) {
            await playOfflineFile(lease, for: track, generation: generation, resumeAt: resumeAt)
            return true
        }
        return false
    }

    private func handleUnblockItemFailure(
        track: Track,
        generation: Int,
        sourceID: AudioSourceID
    ) {
        guard generation == resolveGeneration,
              currentTrack?.id == track.id,
              currentUnblockSourceID == sourceID
        else { return }

        // Capture before the engine goes away: the retry resumes
        // where the stream died (the official-stream failure path
        // already did; this one restarted the song from 0).
        let resumeAt = max(progress, livePlaybackTime)
        currentUnblockSourceID = nil
        unblockSource = nil
        clearEngine()
        releaseCurrentPlaybackResources()
        AudioSpectrum.shared.beginPreparing()

        guard isPlaying || (interruptionActive && wasPlayingBeforeInterruption) else {
            // The stream died while paused (or an interruption ended
            // without resume): the engine is already cleared, so
            // silence here left a pause at the failure point with
            // no cause and no next step. Name it; the play button
            // re-resolves from `progress`.
            AudioSpectrum.shared.reset()
            isBuffering = false
            endAutoAdvanceBackgroundTask()
            NowPlayingManager.shared.updateElapsed(progress, rate: 0)
            ToastCenter.shared.show(String(localized: "《\(track.name)》播放中断，点播放重试"))
            return
        }

        // Re-admit the source that just served the failed stream, so the
        // retry asks it for a fresh (re-signed) address. Re-admitting
        // .custom unconditionally used to be the rule, but when another
        // source won the first race that is useless: Custom already
        // returned nil there and its miss is remembered for a minute.
        // One-shot per generation: if the fresh address fails in the
        // engine too, the song is skipped instead of retried forever.
        if customUnblockRetryGeneration == generation {
            Task {
                if await recoverFromLocalCopy(track: track, generation: generation,
                                              resumeAt: resumeAt > 1 ? resumeAt : 0) { return }
                guard generation == resolveGeneration else { return }
                handleUnplayable(track)
            }
            return
        }
        customUnblockRetryGeneration = generation
        attemptedUnblockSources.remove(sourceID)

        Task {
            let loaded = await resolveAndLoadUnblocked(
                track,
                generation: generation,
                requiresActivePlayback: isPlaying,
                resumeAt: resumeAt > 1 ? resumeAt : 0
            )
            // Paused during the retry is not silence either:
            // `handleUnplayable` stops retryable instead of
            // skipping when playback intent is off, and a loaded
            // retry simply stays paused on its engine item.
            guard loaded else {
                guard generation == resolveGeneration else { return }
                if await recoverFromLocalCopy(track: track, generation: generation,
                                              resumeAt: resumeAt > 1 ? resumeAt : 0) { return }
                guard generation == resolveGeneration else { return }
                handleUnplayable(track)
                return
            }
        }
    }

    /// A NetEase stream or a cached file failed. The song gets one reload,
    /// resuming where it stopped: on the CDN twin when the host could not be
    /// reached (the caching loader already swaps hosts itself, so this covers
    /// streams that bypass it), otherwise from a freshly resolved URL, since a
    /// signature may have expired, the network changed, or the local file
    /// was bad. With no network at all, or when the reload fails for lack of
    /// one, a downloaded copy takes over; any other second failure goes to the
    /// third-party sources, then skips.
    private func handleItemFailure(
        track: Track,
        generation: Int,
        remoteURL: URL?,
        durationMS: Int?,
        error: Error?
    ) {
        guard generation == resolveGeneration,
              currentTrack?.id == track.id,
              currentUnblockSourceID == nil
        else { return }

        clearEngine()
        releaseCurrentPlaybackResources()
        let connectivity = error.map(ConnectivityFailure.matches) ?? false

        guard itemRetryGeneration != generation else {
            if connectivity {
                handleConnectivityItemFailure(track: track, generation: generation)
                return
            }
            Task {
                guard await resolveAndLoadUnblocked(track, generation: generation) else {
                    guard generation == resolveGeneration else { return }
                    if await recoverFromLocalCopy(track: track, generation: generation,
                                                  resumeAt: progress > 1 ? progress : 0) { return }
                    guard generation == resolveGeneration else { return }
                    handleUnplayable(track)
                    return
                }
            }
            return
        }
        itemRetryGeneration = generation
        let twin = remoteURL.flatMap { url in
            error.flatMap { NeteaseCDNHost.failover(from: url, after: $0) }
        }
        // No network at all: the downloaded copy is the only way on.
        if twin == nil, connectivity, usesOfflineQueue {
            handleConnectivityItemFailure(track: track, generation: generation)
            return
        }
        AudioSpectrum.shared.beginPreparing()
        let resumeAt = progress > 1 ? progress : 0
        zzTrace("itemFailure resumeAt=\(resumeAt) error=\(String(describing: error))")
        Task {
            if let twin {
                let result = await loadResolvedURL(track, url: twin, durationMS: durationMS, generation: generation, resumeAt: resumeAt)
                if result == .rejected || result == .failed {
                    guard generation == resolveGeneration else { return }
                    await resolveAndLoad(track, generation: generation, skipsLocalCopies: true, resumeAt: resumeAt)
                }
            } else {
                await resolveAndLoad(track, generation: generation, skipsLocalCopies: remoteURL == nil, resumeAt: resumeAt)
            }
        }
    }

    private func releaseAudioCacheLease(_ leaseID: UUID) {
        Task {
            do {
                try await AudioCache.shared.release(leaseID)
            } catch {
                print("Audio cache could not release its playback lease: \(error)")
            }
        }
    }

    private func releaseCurrentPlaybackResources() {
        // The next-track warm request is deliberately NOT cancelled
        // on a track switch: cancelling it here killed the prefetch
        // POST before the server queued it, so the song being
        // skipped to (the very one just warmed) landed cold. Drop
        // only the reference -- the detached task still delivers
        // the warm, its completion guard sees the reset attempt
        // signature and leaves the new warm task's state alone,
        // and a fresh warm for the new queue can start at once.
        // Account changes still cancel it (resetForMusicAccountChange).
        sourceWarmTask = nil
        let cacheLease = audioCacheLease
        audioCacheLease = nil
        streamCache?.cancel()
        streamCache = nil
        if let cacheLease {
            releaseAudioCacheLease(cacheLease)
        }
        releaseOfflineLease()
    }

    private func displayLyrics(_ response: LyricResponse) {
        lyrics = LyricsParser.parse(response, track: currentTrack)
    }

    func selectLyricsSource(_ source: LyricsSource) async {
        guard let track = currentTrack else { return }
        lyricsSourceSelectionID &+= 1
        let selectionID = lyricsSourceSelectionID
        let previousSource = lyricsSource
        lyricsLoad?.task.cancel()
        lyricsLoad = nil
        // Save the preference only once the source actually
        // delivered: saving up front left a failed source as the
        // standing preference while the checkmark showed the old
        // one (or, with no lyrics yet, poisoned every later play).
        let loaded = await loadLyrics(for: track, generation: resolveGeneration,
                                      userInitiated: true, explicitSource: source)
        // A newer pick superseded this one while it loaded: its
        // failure must not restore the old source over the new pick.
        guard selectionID == lyricsSourceSelectionID else { return }
        if loaded {
            source.save(for: track)
        } else if currentTrack?.id == track.id {
            lyricsSource = previousSource
        }
        scheduleLyricsResync()
    }

    func loadCurrentLyricsIfNeeded() async {
        guard lyrics == nil, let track = currentTrack else { return }
        _ = await loadLyrics(for: track, generation: resolveGeneration)
    }

    @discardableResult
    private func loadLyrics(for track: Track, generation: Int, userInitiated: Bool = false,
                            explicitSource: LyricsSource? = nil) async -> Bool {
        guard generation == resolveGeneration, currentTrack?.id == track.id else { return false }
        if let pending = lyricsLoad, pending.trackID == track.id, pending.generation == generation,
           explicitSource == nil {
            return await pending.task.value
        }
        lyricsLoad?.task.cancel()
        lyricsLoadFailed = false
        // Owned by the player, so closing the lyric view does not cancel a
        // useful request. Startup and presentation share this same task.
        let requestID = UUID()
        lyricsRequestID = requestID
        let source = explicitSource ?? LyricsSource.saved(for: track)
        if lyrics == nil { lyricsSource = source }
        lyricsSourceLoading = true
        let task = Task { await fetchLyrics(for: track, generation: generation, source: source, requestID: requestID, userInitiated: userInitiated) }
        lyricsLoad = (track.id, generation, requestID, task)
        let loaded = await task.value
        if lyricsLoad?.requestID == requestID {
            lyricsLoad = nil
        }
        return loaded
    }

    /// Stored lyrics for a cached/downloaded song, when they may
    /// answer the requested source offline: an exact match, stored
    /// automatic words for a manual request, or stored manual words
    /// for an automatic one -- never a different manual source
    /// silently standing in for the picked one (see
    /// `StoredLyrics.canServeOffline`).
    private func storedLyrics(for track: Track, source: LyricsSource, scope: String?) async -> OfflineMetadataStore.StoredLyrics? {
        guard let scope,
              let stored = await OfflineMetadataStore.shared.lyrics(trackID: track.id, scope: scope),
              stored.canServeOffline(source) else { return nil }
        return stored
    }

    private func fetchLyrics(for track: Track, generation: Int, source: LyricsSource, requestID: UUID, userInitiated: Bool) async -> Bool {
        let scope = offlineAccountScope
        defer { if lyricsRequestID == requestID { lyricsSourceLoading = false } }
        do {
            if usesOfflineQueue {
                // Offline, the stored copy is the only lyrics there
                // are: a downloaded/cached song used to show none
                // even though its words were fetched while online.
                guard let stored = await storedLyrics(for: track, source: source, scope: scope) else {
                    throw URLError(.notConnectedToInternet)
                }
                // Scope too: an account switch during the stored
                // read must not display the previous account's
                // offline words under the new session.
                guard !Task.isCancelled, lyricsRequestID == requestID,
                      generation == resolveGeneration, currentTrack?.id == track.id,
                      offlineAccountScope == scope else { return false }
                displayLyrics(stored.response)
                lyricsSource = source
                resolvedLyricsSource = stored.resolvedSource
                lyricsLoadFailed = false
                updateLyricsCursor(at: livePlaybackTime)
                return true
            }
            let selection = try await AlternativeLyricsAPI.resolve(track: track, source: source, onUpdate: { [weak self] interim in
                await MainActor.run {
                    guard let self, self.lyricsRequestID == requestID,
                          self.resolveGeneration == generation, self.currentTrack?.id == track.id else { return }
                    self.displayLyrics(interim.response)
                    self.lyricsSource = source
                    self.resolvedLyricsSource = interim.source
                    self.updateLyricsCursor(at: self.livePlaybackTime)
                }
            })
            guard !Task.isCancelled, lyricsRequestID == requestID,
                  generation == resolveGeneration, currentTrack?.id == track.id else { return false }
            displayLyrics(selection.response)
            lyricsSource = source
            resolvedLyricsSource = selection.source
            updateLyricsCursor(at: livePlaybackTime)
            if let scope, SettingsManager.shared.enableAudioCache || DownloadManager.shared.isDownloaded(trackID: track.id) {
                await OfflineMetadataStore.shared.keepPlaybackData(track: track, scope: scope)
                try? await OfflineMetadataStore.shared.saveLyrics(
                    .init(requestedSource: source, resolvedSource: selection.source,
                          response: selection.response),
                    trackID: track.id, scope: scope)
            }
            return true
        } catch {
            guard !Task.isCancelled, lyricsRequestID == requestID,
                  generation == resolveGeneration, currentTrack?.id == track.id else { return false }
            // A network failure with stored words on disk shows
            // those instead of a failure state.
            if lyrics == nil, let stored = await storedLyrics(for: track, source: source, scope: scope) {
                guard !Task.isCancelled, lyricsRequestID == requestID,
                      generation == resolveGeneration, currentTrack?.id == track.id,
                      offlineAccountScope == scope else { return false }
                displayLyrics(stored.response)
                lyricsSource = source
                resolvedLyricsSource = stored.resolvedSource
                lyricsLoadFailed = false
                updateLyricsCursor(at: livePlaybackTime)
                return true
            }
            lyricsLoadFailed = lyrics == nil
            // Automatic offline loads stay quiet: no network is not
            // a lyrics failure worth a toast on every track change.
            if userInitiated || !usesOfflineQueue,
               let message = source.failureToast(for: error, userInitiated: userInitiated, keptLyrics: !(lyrics?.isEmpty ?? true)) {
                ToastCenter.shared.show(message)
            }
            // Interim automatic lyrics already on screen count as
            // delivered; anything else leaves the preference and
            // the checkmark where they were.
            return lyrics != nil && lyricsSource == source
        }
    }

    // MARK: - Offline playback

    /// Downloads belong to one account; see `activateAccount`.
    private var offlineAccountScope: String? { AccountStore.shared.offlineScope }
    private var usesOfflineQueue: Bool { networkState.isKnown && !networkState.connected }

    private func nextCandidates() -> [PlaybackQueueCandidate] {
        PlaybackQueuePlan.next(queue: activeQueue, currentIndex: currentIndex, inserted: playNextList,
                               fm: fmUpcoming, isFM: isFMMode, repeatAll: repeatMode == .all && source.qishuiFeed == nil)
    }

    /// Everything the prefetch window depends on. `@Published` fires before
    /// the value lands, so the update itself waits for the next turn.
    private func observePrefetchInputs() {
        let player: [AnyPublisher<Void, Never>] = [
            $queue.map { _ in }.eraseToAnyPublisher(), $shuffledQueue.map { _ in }.eraseToAnyPublisher(),
            $shuffleEnabled.map { _ in }.eraseToAnyPublisher(), $playNextList.map { _ in }.eraseToAnyPublisher(),
            $currentIndex.map { _ in }.eraseToAnyPublisher(), $currentTrack.map { _ in }.eraseToAnyPublisher(),
            $fmUpcoming.map { _ in }.eraseToAnyPublisher(), $isFMMode.map { _ in }.eraseToAnyPublisher(),
            $repeatMode.map { _ in }.eraseToAnyPublisher(), $isPlaying.map { _ in }.eraseToAnyPublisher(),
            $isBuffering.map { _ in }.eraseToAnyPublisher(),
        ]
        let environment: [AnyPublisher<Void, Never>] = [
            DownloadManager.shared.$network.map { _ in }.eraseToAnyPublisher(),
            DownloadManager.shared.$jobs.map { _ in }.eraseToAnyPublisher(),
            SettingsManager.shared.$enableAudioCache.map { _ in }.eraseToAnyPublisher(),
            SettingsManager.shared.$audioQuality.map { _ in }.eraseToAnyPublisher(),
            SettingsManager.shared.$alwaysHighestAudioQuality.map { _ in }.eraseToAnyPublisher(),
            NotificationCenter.default.publisher(for: .NSProcessInfoPowerStateDidChange).map { _ in }.eraseToAnyPublisher(),
        ]
        Publishers.MergeMany(player + environment)
            .sink { [weak self] _ in self?.scheduleUpdatePrefetch() }
            .store(in: &prefetchObservations)
    }

    private func scheduleUpdatePrefetch() {
        guard !prefetchUpdateScheduled else { return }
        prefetchUpdateScheduled = true
        Task { @MainActor [weak self] in
            guard let self else { return }
            self.prefetchUpdateScheduled = false
            // Current song started / queue changed: warm the next
            // tracks on the server right away, independent of the
            // local cache-fill gates in updatePrefetch.
            self.warmNextSourceIfNeeded()
            self.updatePrefetch()
        }
    }

    /// Warms the next six tracks on the server
    /// (`POST v1/me/prefetch`, one batch): the server resolves and
    /// caches them in the background without writing playback
    /// logs, so a switch -- automatic or an early manual skip --
    /// is a cache hit, and a tap while the warm race is still
    /// running joins that race server-side instead of starting a
    /// second one. The quality is the playback preference, so the
    /// cached entries are keyed at the tier the switch will ask
    /// for. Six tracks, not three: a cold playlist start resolved
    /// the first song for 3.5s and only then started warming, so
    /// the next songs landed 4.5-5.3s after that (2026-12-20);
    /// the wider window covers a run of early skips while the
    /// server's priority gate keeps the nearest tracks first.
    ///
    /// Fires in parallel with the current song's own resolve (not
    /// after it starts sounding, not near its end): server-side
    /// the foreground resolve never queues behind prefetch and
    /// background source calls yield to it, so serializing here
    /// only stacked the two cold starts. The gates below make
    /// repeats cheap and failures
    /// retryable: one in-flight attempt at a time, a failed
    /// attempt retries after 30s, and an accepted warm repeats
    /// after 3 minutes -- 202 only means queued, not resolved
    /// (the server race can still lose), so re-asking sooner is
    /// what turns a lost prefetch into a warm cache before the
    /// skip; it also keeps a long pause from leaving expired
    /// addresses behind. A changed queue is a new signature and
    /// warms immediately.
    private func warmNextSourceIfNeeded() {
        guard sourceWarmTask == nil,
              let current = currentTrack,
              // Playing, or starting: the warm batch goes out while
              // the first song is still resolving/buffering instead
              // of waiting for sound. A plain pause does not warm.
              isPlaying || trackResolution != nil,
              networkState.connected,
              !ProcessInfo.processInfo.isLowPowerModeEnabled else { return }
        var seen: Set<Int> = [current.id]
        let next = nextCandidates().map(\.track)
            .filter { seen.insert($0.id).inserted }
            .prefix(6)
        guard !next.isEmpty else { return }
        let nextIDs = next.map(\.id)
        let quality = SettingsManager.shared.preferredPlaybackQuality
        // Quality is part of the signature: changing the quality
        // preference used to leave the next tracks warmed only at
        // the old tier for the whole cooldown.
        if let attempt = warmAttempt,
           attempt.currentID == current.id, attempt.nextIDs == nextIDs,
           attempt.quality == quality.rawValue {
            let age = Date().timeIntervalSince(attempt.at)
            if attempt.succeeded, age < 180 { return }
            if !attempt.succeeded, age < 30 { return }
        }
        let queries = next.map { UnblockQuery(track: $0) }
        // Record the attempt up front so the next check does not
        // start a second one while this is in flight; the outcome
        // overwrites it on completion.
        let attemptAt = Date()
        warmAttempt = (current.id, nextIDs, quality.rawValue, attemptAt, false)
        sourceWarmTask = Task { [weak self] in
            let accepted = await ImunServerAPI.shared.prefetchOnServer(
                queries, quality: quality)
            guard let self else { return }
            // Only this attempt owns the state: a skip meanwhile
            // reset it (and may have started a new warm task,
            // whose reference this late completion must not clear).
            guard self.warmAttempt?.currentID == current.id,
                  self.warmAttempt?.nextIDs == nextIDs,
                  self.warmAttempt?.quality == quality.rawValue,
                  self.warmAttempt?.at == attemptAt else { return }
            self.sourceWarmTask = nil
            self.warmAttempt = (current.id, nextIDs, quality.rawValue, Date(), accepted)
            // The queue may have changed while this POST was in
            // flight (shuffle toggle, play-next insert, feed
            // refill): the single-flight gate dropped that warm,
            // and nothing re-triggered it, leaving the new next
            // tracks cold for the whole cooldown. Re-check once;
            // an unchanged signature returns immediately above.
            self.scheduleUpdatePrefetch()
        }
    }

    /// Playlist-open preheat: warm the first six tracks (head
    /// priority) the moment the playlist page has its tracks, so
    /// pressing play -- or tapping an early row -- does not pay a
    /// cold resolve for the first song and then wait on the next
    /// ones. Head priority queues behind the playing song's
    /// next-track window server-side and never supersedes it, so
    /// browsing playlists cannot starve playback. Same cooldown
    /// shape as the next-track warm: accepted repeats after
    /// 3 minutes, failures retry after 30s.
    ///
    /// The server warm alone still left the tap itself paying
    /// CDN buffering: the address was warm, the bytes were not
    /// on the phone. So the head's first songs also land in the
    /// local cache ahead of the tap (`prefetchPlaylistHead`),
    /// under stricter gates than the server warm.
    func warmPlaylistHead(_ tracks: [Track]) {
        prefetchPlaylistHead(tracks)
        // A head asked for while a warm is in flight is not
        // dropped: the latest one warms when it lands (the
        // next-track warm already re-checks this way).
        if headWarmTask != nil { pendingHeadWarmTracks = tracks; return }
        guard networkState.connected,
              !ProcessInfo.processInfo.isLowPowerModeEnabled else { return }
        var seen: Set<Int> = []
        let head = tracks.filter { seen.insert($0.id).inserted }.prefix(6)
        guard !head.isEmpty else { return }
        // Already playing from this head: the next-track warm
        // covers it at higher priority.
        if isPlaying, let current = currentTrack,
           head.contains(where: { $0.id == current.id }) { return }
        let ids = head.map(\.id)
        let quality = SettingsManager.shared.preferredPlaybackQuality
        if let attempt = headWarmAttempt,
           attempt.ids == ids, attempt.quality == quality.rawValue {
            let age = Date().timeIntervalSince(attempt.at)
            if attempt.succeeded, age < 180 { return }
            if !attempt.succeeded, age < 30 { return }
        }
        let queries = head.map { UnblockQuery(track: $0) }
        let attemptAt = Date()
        headWarmAttempt = (ids, quality.rawValue, attemptAt, false)
        headWarmTask = Task { [weak self] in
            let accepted = await ImunServerAPI.shared.prefetchOnServer(
                queries, quality: quality, priority: "head")
            guard let self,
                  self.headWarmAttempt?.ids == ids,
                  self.headWarmAttempt?.quality == quality.rawValue,
                  self.headWarmAttempt?.at == attemptAt else { return }
            self.headWarmTask = nil
            self.headWarmAttempt = (ids, quality.rawValue, Date(), accepted)
            if let pending = self.pendingHeadWarmTracks {
                self.pendingHeadWarmTracks = nil
                self.warmPlaylistHead(pending)
            }
        }
    }

    /// Lands a just-appeared playlist / mode queue's first songs
    /// in the local cache before the tap, so play-all and the
    /// first skips are local files. Speculative bytes, so the
    /// gates are stricter than the playing queue's window:
    /// unmetered link only (browsing must not spend cellular
    /// data on songs that may never be tapped -- the server
    /// warm still covers their resolve), cache enabled, and
    /// nothing playing or resolving and no paused queue window
    /// still filling, so it never splits the link with the
    /// stream or the real next tracks. `startPlaying` cancels
    /// it; whatever already landed plays instantly and the
    /// queue window takes over from there. Re-asking with the
    /// same head is a no-op in the prefetcher, so a page that
    /// warms twice (seeded snapshot, then fresh detail) does
    /// not restart the fill.
    private func prefetchPlaylistHead(_ tracks: [Track]) {
        guard SettingsManager.shared.enableAudioCache,
              QueuePrefetcher.permits(network: networkState,
                                      lowPower: ProcessInfo.processInfo.isLowPowerModeEnabled),
              !isPlaying, trackResolution == nil,
              queuePrefetcher.currentRequest == nil
        else {
            headPrefetcher.update(nil)
            return
        }
        var seen: Set<Int> = []
        let head = PrefetchLimits.head.window(
            tracks.filter { seen.insert($0.id).inserted })
        guard !head.isEmpty else {
            headPrefetcher.update(nil)
            return
        }
        let scope = offlineAccountScope
        let pending = Set(DownloadManager.shared.pendingJobs
            .filter { $0.accountScope == scope }.map(\.track.id))
        // No current song: 0 is the sentinel, the window is the
        // head itself, first song included.
        headPrefetcher.update(QueuePrefetchRequest(
            scope: scope, currentTrackID: 0, tracks: head,
            quality: SettingsManager.shared.preferredPlaybackQuality.rawValue,
            pendingDownloadTrackIDs: pending, limits: .head,
            allowsExpensiveNetwork: false))
    }

    private func updatePrefetch() {
        // The speculative head fill only runs while nothing is
        // playing on an unmetered link; a resume, a switch to
        // cellular, Low Power or turning the cache off stops it
        // here (its triggers are the same publishers that re-run
        // this). Starting a song cancels it in `startPlaying`.
        if isPlaying
            || !SettingsManager.shared.enableAudioCache
            || !QueuePrefetcher.permits(
                network: networkState,
                lowPower: ProcessInfo.processInfo.isLowPowerModeEnabled) {
            headPrefetcher.update(nil)
        }
        // Rolling advance: the window was already established
        // for the previous song and this song sat inside it, so
        // it stays fully open and admits one more at the tail
        // (播一首补一首) instead of closing for the staged
        // opening and cancelling downloads of songs still
        // upcoming. A cold start / new queue -- this song was
        // not in the old window, or the tail no longer overlaps
        // -- still opens in stages. The prefetcher re-checks
        // the same overlap before keeping its worker.
        let quality = SettingsManager.shared.preferredPlaybackQuality.rawValue
        var rolling = false
        if let current = currentTrack,
           let existing = queuePrefetcher.currentRequest,
           existing.currentTrackID != current.id,
           existing.scope == offlineAccountScope,
           existing.quality == quality,
           let advanced = existing.tracks.firstIndex(where: { $0.id == current.id }) {
            let overlap = existing.tracks.dropFirst(advanced + 1).map(\.id)
            let candidates = nextCandidates().map(\.track.id)
            rolling = overlap == Array(candidates.prefix(overlap.count))
        }
        // Buffering / still resolving the current song: hold the
        // existing window instead of letting its downloads compete
        // with the stream that is already starving (or with the
        // foreground resolve). Keeping them running through a
        // stall is what turned one underrun into 播一下卡一下:
        // the fill saturated the link, the stream recovered a
        // second of audio, played it, and starved again. The
        // window and its accounting survive the hold; the
        // isBuffering publisher re-runs this when sound returns
        // and the same request resumes the fill. One exception:
        // a rolling advance that is merely resolving (not yet
        // buffering) keeps its window -- suspending on every
        // track change discarded the in-flight song's partial
        // transfer and re-downloaded it, on cellular spending
        // the same bytes twice. The rollover update below drops
        // the song now playing from the window; if the stream
        // then actually buffers, this branch suspends as before.
        if isPlaying, isBuffering || (trackResolution != nil && !rolling),
           SettingsManager.shared.enableAudioCache,
           QueuePrefetcher.permitsMetered(network: networkState,
                                           lowPower: ProcessInfo.processInfo.isLowPowerModeEnabled) {
            queuePrefetcher.suspend()
            return
        }
        // A metered network lands its narrower three-song
        // window (see PrefetchLimits.cellular); Low Data Mode
        // and Low Power land nothing on any network. Gating the
        // whole fill on an unmetered link left cellular
        // switches buffering from the CDN despite the server
        // warm-up.
        guard SettingsManager.shared.enableAudioCache,
              QueuePrefetcher.permitsMetered(network: networkState, lowPower: ProcessInfo.processInfo.isLowPowerModeEnabled)
        else { queuePrefetcher.update(nil); return }
        guard !isBuffering, let current = currentTrack else {
            if currentTrack == nil { queuePrefetcher.update(nil) }
            return
        }
        // The local cache fill opens in stages (the clock
        // re-triggers at each stage; see PrefetchWindowPlan):
        // the next song alone a few seconds in -- sounding, not
        // buffering, background lane, suspended outright if the
        // stream starves -- then the full window at 10s, widening
        // the same window without restarting the next song's
        // transfer. Before the first stage it would compete with
        // the current song's own start-up buffering; the server
        // warm-up above covers a skip in the first seconds. A
        // current song playing from a local file has no stream
        // to protect, so its full window opens at once and a run
        // of skips stays on local files. Once a stage has opened
        // for this track it stays open (a seek back to the start
        // does not cancel downloads already under way).
        let fullWindowOpen = rolling
            || queuePrefetchWindowTrackID == current.id
            || PrefetchWindowPlan.shouldOpen(position: livePlaybackTime, duration: duration)
            || engine.sourceURL?.isFileURL == true
        let nextWindowOpen = fullWindowOpen
            || queuePrefetchNextTrackID == current.id
            || PrefetchWindowPlan.shouldOpenNext(position: livePlaybackTime, duration: duration)
        if isPlaying, !nextWindowOpen {
            queuePrefetcher.update(nil)
            return
        }
        // Until the full window opens, only the next song lands;
        // the widening update at 10s adds the songs after it.
        // Once open: five ahead on WiFi, three on cellular.
        let limits = !fullWindowOpen ? PrefetchLimits.nextOnly
            : QueuePrefetcher.permits(network: networkState,
                                      lowPower: ProcessInfo.processInfo.isLowPowerModeEnabled)
            ? PrefetchLimits.playback : PrefetchLimits.cellular
        let upcoming = limits.window(nextCandidates().map(\.track))
        guard !upcoming.isEmpty else { queuePrefetcher.update(nil); return }
        let scope = offlineAccountScope
        let pending = Set(DownloadManager.shared.pendingJobs.filter { $0.accountScope == scope }.map(\.track.id))
        let request = QueuePrefetchRequest(scope: scope, currentTrackID: current.id, tracks: upcoming,
                                     quality: quality,
                                     pendingDownloadTrackIDs: pending, limits: limits,
                                     allowsExpensiveNetwork: networkState.expensive)
        // Paused: keep a still-valid window downloading instead of
        // cancelling it and re-resolving every address on resume.
        // But a queue/quality change while paused used to leave
        // the old window running to completion -- downloading the
        // old next tracks at the old tier, whose commit could
        // overwrite a better cached copy of the same song (one
        // slot per track). A changed window stops now and starts
        // fresh on resume; an unchanged one only re-checks
        // pending downloads.
        if !isPlaying {
            if queuePrefetcher.currentRequest == request || rolling {
                queuePrefetcher.update(request)
            } else {
                queuePrefetcher.update(nil)
            }
            return
        }
        queuePrefetcher.update(request)
    }

    /// A downloaded copy of the track. Online it must match the chosen quality
    /// or better; offline, any quality will do.
    private func acquireOfflineLease(for track: Track, generation: Int, reusing lease: OfflinePlaybackLease? = nil,
                                     anyQuality: Bool = false,
                                     preferredQuality: String? = nil) async -> OfflinePlaybackLease? {
        let scope = offlineAccountScope
        var lease = lease
        if lease == nil, let scope {
            lease = try? await OfflineStore.shared.acquire(accountScope: scope, trackID: track.id,
                preferredQuality: preferredQuality ?? SettingsManager.shared.preferredPlaybackQuality.rawValue,
                allowLowerQuality: anyQuality || !networkState.connected)
        }
        guard let lease else { return nil }
        guard generation == resolveGeneration, scope == offlineAccountScope,
              lease.descriptor.identity.accountScope == scope else {
            try? await OfflineStore.shared.release(lease)
            return nil
        }
        return lease
    }

    private func playOfflineFile(_ lease: OfflinePlaybackLease, for track: Track, generation: Int,
                                 resumeAt: TimeInterval = 0) async {
        // Reached from connectivity recovery too, where the failed
        // stream's unblock identity is still set: leaving it made
        // this file's failure take the online unblock recovery
        // instead of the offline one.
        currentUnblockSourceID = nil
        unblockSource = nil
        servedQishuiQualityOption = nil
        servedQuality = AudioQualityCheck.localLevel(url: lease.url, reported: lease.descriptor.identity.quality)
        let result = await installResolvedAsset(AVURLAsset(url: lease.url), for: track, generation: generation,
                                       durationMS: lease.descriptor.duration.isFinite
                                           ? Int(min(max(lease.descriptor.duration, 0), 86_400) * 1000)
                                           : 0,
                                       offlineLease: lease, resumeAt: resumeAt)
        // A downloaded notice/corrupt file used to return silently
        // with isPlaying stuck true. Re-resolve online skipping the
        // local copy; offline, report/skip like any missing song.
        guard result == .rejected || result == .failed,
              generation == resolveGeneration else { return }
        servedQuality = nil
        if usesOfflineQueue {
            unavailableOffline(track, generation: generation)
        } else {
            await resolveAndLoad(track, generation: generation,
                                 skipsLocalCopies: true, resumeAt: resumeAt)
        }
    }

    /// The stream died for lack of network. A download of the same song picks
    /// up where it stopped; otherwise the song is reported or skipped.
    private func handleConnectivityItemFailure(track: Track, generation: Int) {
        guard generation == resolveGeneration, currentTrack?.id == track.id else { return }
        let position = max(progress, livePlaybackTime)
        resolveGeneration += 1
        let recovery = resolveGeneration
        clearEngine()
        releaseCurrentPlaybackResources()
        Task {
            // Cache copy first, then a download: this path used to
            // look only for a download, so a song held by the song
            // cache was reported/skipped when the network died
            // mid-play. `recoverFromLocalCopy` is once per song
            // start, so a local copy dying at the same point
            // cannot loop through here.
            if await recoverFromLocalCopy(track: track, generation: recovery,
                                          resumeAt: position) { return }
            guard recovery == resolveGeneration else { return }
            unavailableOffline(track, generation: recovery, autoAdvance: currentWasAdvanced && position < 0.5)
        }
    }

    private func releaseOfflineLease() {
        guard let lease = offlinePlaybackLease else { return }
        offlinePlaybackLease = nil
        Task { try? await OfflineStore.shared.release(lease) }
    }

    private func unavailableOffline(_ track: Track, generation: Int, autoAdvance: Bool? = nil) {
        guard generation == resolveGeneration else { return }
        if autoAdvance ?? currentWasAdvanced {
            advanceOffline(initialSkipped: 1, excludingFailedCurrent: true)
            return
        }
        clearEngine()
        releaseCurrentPlaybackResources()
        isPlaying = false
        isBuffering = false
        // Terminal stop: a stale failure-advance flag would keep the
        // old streak alive into the next manual start.
        advancingAfterFailure = false
        offlineIssue = .init(kind: .missingTrack, trackName: track.name)
        NowPlayingManager.shared.updateElapsed(progress, rate: 0)
    }

    func playNextAvailableOffline() {
        offlineIssue = nil
        advanceOffline(userInitiated: true)
    }

    /// Walks the upcoming list for the first song that is on this device.
    /// A manual entry (next button, the offline alert's button, FM
    /// next/trash while offline) lands as a manual start; the
    /// failure-skip entry keeps the streak and failure memory.
    private func advanceOffline(initialSkipped: Int = 0, excludingFailedCurrent: Bool = false,
                                userInitiated: Bool = false) {
        offlineScan?.cancel()
        let requestID = UUID()
        offlineScanID = requestID
        resolveGeneration += 1
        let generation = resolveGeneration
        let scope = offlineAccountScope
        let candidates = PlaybackQueuePlan.offlineCandidates(
            nextCandidates(), currentIndex: currentIndex,
            currentID: currentTrack?.id, userInitiated: userInitiated,
            excludingFailedCurrent: excludingFailedCurrent)
        clearEngine()
        releaseCurrentPlaybackResources()
        isPlaying = false
        offlineScan = Task { [weak self] in
            guard let self, !Task.isCancelled, self.offlineScanID == requestID else { return }
            let selected = try? await OfflineQueueSelector.firstAvailable(candidates, scope: scope,
                quality: SettingsManager.shared.preferredPlaybackQuality.rawValue, store: .shared,
                isCached: { await self.isCachedForOffline($0) })
            guard !Task.isCancelled, self.offlineScanID == requestID, self.resolveGeneration == generation,
                  self.offlineAccountScope == scope else {
                if let lease = selected?.lease { try? await OfflineStore.shared.release(lease) }
                return
            }
            self.offlineScan = nil
            guard let selected else {
                self.offlineAdvancePendingCount = 0
                self.pendingAutoAdvance = false
                self.advancingAfterFailure = false
                self.offlineIssue = .init(kind: .emptyQueue, trackName: nil)
                self.isBuffering = false
                NowPlayingManager.shared.updateElapsed(self.progress, rate: 0)
                return
            }
            // The queue may have been edited while the scan ran.
            guard self.stillHolds(selected.candidate) else {
                if let lease = selected.lease { try? await OfflineStore.shared.release(lease) }
                self.advanceOffline(initialSkipped: initialSkipped, excludingFailedCurrent: excludingFailedCurrent,
                                    userInitiated: userInitiated)
                return
            }
            switch selected.candidate.origin {
            case .inserted(let index):
                self.recordPlayNextHistory(for: selected.candidate.track)
                self.playNextList.removeSubrange(0...index)
            case .queue(let index):
                if !self.playNextList.isEmpty { self.playNextList.removeAll() }
                // Picked from the repeat-all wrap rows under
                // shuffle: this song heads a re-shuffled cycle
                // instead of the old order replaying.
                if self.shuffleEnabled, self.repeatMode == .all,
                   self.shuffledQueue.count > 1, index <= self.currentIndex {
                    self.shuffledQueue = PlaybackQueuePlan.reshuffledCycle(
                        keepingFirstAt: index, in: self.shuffledQueue)
                    self.currentIndex = 0
                } else {
                    self.currentIndex = index
                }
            case .fm(let index): self.fmUpcoming.removeSubrange(0...index)
            }
            let skipped = initialSkipped + selected.skipped
            self.pendingAutoAdvance = true
            // Capture before startPlaying clears it: extras queued
            // during the scan each advance one more song.
            let extraAdvances = self.offlineAdvancePendingCount
            self.startPlaying(selected.candidate.track, localLease: selected.lease,
                              userInitiated: userInitiated)
            if skipped > 0 { ToastCenter.shared.show(String(localized: "已跳过 \(skipped) 首未下载歌曲")) }
            var advancesLeft = extraAdvances
            while advancesLeft > 0 {
                advancesLeft -= 1
                self.offlineAdvancePendingCount = advancesLeft
                let before = self.rememberedAdvanceSnapshot
                self.advanceToNext(userInitiated: true)
                // A fresh scan carries the remaining count; a
                // synchronous advance loops here. An advance that
                // changed nothing (end of queue, wrong platform)
                // drops the rest instead of leaving them counted
                // for a later advance to replay unasked.
                if self.offlineScan != nil { break }
                if !RememberedAdvancePlan.advanceWasConsumed(
                    before: before, after: self.rememberedAdvanceSnapshot) {
                    self.offlineAdvancePendingCount = 0
                    break
                }
            }
        }
    }

    /// Whether the song cache can play the track without the network.
    private func isCachedForOffline(_ trackID: Int) async -> Bool {
        guard SettingsManager.shared.enableAudioCache else { return false }
        return (try? await AudioCache.shared.fallbackEntry(for: trackID)) != nil
    }

    private func stillHolds(_ candidate: PlaybackQueueCandidate) -> Bool {
        switch candidate.origin {
        case .inserted(let index): return playNextList.indices.contains(index) && playNextList[index].id == candidate.track.id
        case .queue(let index): return activeQueue.indices.contains(index) && activeQueue[index].id == candidate.track.id
        case .fm(let index): return fmUpcoming.indices.contains(index) && fmUpcoming[index].id == candidate.track.id
        }
    }

    /// Downloads belong to one account. Audio leased under the previous
    /// account stops, and the offline queue scan starts over.
    func activateAccount(scope: String?) {
        if let snapshot = accountResetSnapshot {
            accountResetSnapshot = nil
            if let scope, snapshot.scopes.contains(scope), currentTrack == nil {
                offlineActivatedScope = scope
                applyPlaybackSession(snapshot.session)
                recentContexts = snapshot.recents
                isPlaying = false
                NowPlayingManager.shared.updateMetadata(for: snapshot.session.currentTrack, duration: duration)
                persistState()
                scheduleUpdatePrefetch()
                return
            }
        }
        guard offlineActivatedScope != scope else { return }
        offlineActivatedScope = scope
        offlineScan?.cancel()
        offlineScan = nil
        offlineScanID = UUID()
        offlineIssue = nil
        scheduleUpdatePrefetch()
        guard offlinePlaybackLease != nil else { return }
        resolveGeneration += 1
        clearEngine()
        releaseCurrentPlaybackResources()
        isPlaying = false
        NowPlayingManager.shared.updateElapsed(progress, rate: 0)
    }

    // MARK: - Scrobble

    private func samplePlaybackReporting() {
        guard !isScrubbing, pendingSeek == nil else { return }
        samplePlaybackReporting(position: engine.currentPlaybackTime ?? progress,
            advancing: isPlaying && !isBuffering && engine.state == .playing)
    }


    private func samplePlaybackReporting(position: TimeInterval, advancing: Bool) {
        kugouReporter.sample(position: position, advancing: advancing)
        cloudHistoryReporter.sample(position: position, advancing: advancing)
    }

    private func scrobbleStartIfNeeded() {
        guard let track = currentTrack else { return }
        if !isTrial { cloudHistoryReporter.begin(track) }
        kugouReporter.begin(track: track, position: engine.currentPlaybackTime ?? progress)
        guard historySession == nil else { return }
        let sourceID = source.sourceID > 0 ? source.sourceID : track.album.id
        historySession = historyReporter.start(trackID: track.id, sourceID: sourceID,
            duration: track.duration, quality: servedQuality, fee: track.fee, bitrate: reportingBitrate)
    }

    private func scrobbleIfNeeded(completed: Bool) {
        cloudHistoryReporter.finish()
        if source.qishuiFeed != nil { qishuiContinuation.record(currentTrack, position: progress) }
        kugouReporter.finish(position: engine.currentPlaybackTime ?? progress, completed: completed)
        guard let session = historySession, !scrobbled else { return }
        scrobbled = true
        historyReporter.finish(session, playbackTime: progress, duration: duration, completed: completed)
    }

    // MARK: - Shuffle helpers

    private func reshuffle(keeping first: Track, atQueueIndex queueIndex: Int? = nil) {
        var rest = queue
        // Remove the exact occurrence being kept, not the first copy
        // of a repeated song.
        if let queueIndex, rest.indices.contains(queueIndex), rest[queueIndex].id == first.id {
            rest.remove(at: queueIndex)
        } else if let index = rest.firstIndex(where: { $0.id == first.id }) {
            rest.remove(at: index)
        }
        rest.shuffle()
        shuffledQueue = [first] + rest
    }

    // MARK: - Persistence

    private static let recentContextsLimit = 6

    private func recordRecent(_ context: PlayContext) {
        recentContexts.removeAll { $0 == context }
        recentContexts.insert(context, at: 0)
        if recentContexts.count > Self.recentContextsLimit {
            recentContexts.removeLast(recentContexts.count - Self.recentContextsLimit)
        }
    }

    /// Reloads a place from the recents list and starts playing it again.
    func play(context: PlayContext) {
        // Personal FM is a stream, not a fixed list — restart it in place.
        guard context.kind != .fm else { return startFM() }
        Task {
            do {
                guard let resolved = try await resolve(context) else { return }
                play(tracks: resolved.tracks, source: resolved.source, context: context)
            } catch {
                ToastCenter.shared.show(error.localizedDescription)
            }
        }
    }

    func resolve(_ context: PlayContext) async throws -> (tracks: [Track], source: PlaySource)? {
        try await OfflineContextResolver.resolve(context, offline: usesOfflineQueue) { try await resolveOnline(context) }
    }

    private func resolveOnline(_ context: PlayContext) async throws -> (tracks: [Track], source: PlaySource)? {
        switch context.kind {
        case .fm:
            return nil
        case .album:
            return (try await NeteaseAPI.album(id: context.id).songs, .album(context.id))
        case .artist:
            return (try await NeteaseAPI.artist(id: context.id).hotSongs, .artist(context.id))
        case .daily:
            return (try await NeteaseAPI.dailyRecommendSongs(), .daily)
        case .cloud:
            let songs = try await NeteaseAPI.cloudSongs().data?.compactMap(\.simpleSong) ?? []
            return (songs, .cloud)
        case .recents:
            if MusicProviderContext.shared.current == .qishui {
                return (try await NeteaseAPI.recentSongs().map(\.song), .none)
            }
            guard let uid = AccountStore.shared.profile?.userId else { return nil }
            return (try await NeteaseAPI.playRecords(uid: uid, week: false).map(\.song), .none)
        case .heartbeat:
            // Regenerated from a fresh seed, the same way the Home card does it.
            guard let liked = AccountStore.shared.likedSongsPlaylist,
                  let seed = AccountStore.shared.likedTrackIDs.randomElement() else { return nil }
            let tracks = try await NeteaseAPI.intelligenceList(songID: seed, playlistID: liked.id)
            return (tracks, .playlist(liked.id))
        case .playlist:
            let response = try await NeteaseAPI.playlistDetail(id: context.id)
            if response.playlist.qishuiFeed != nil {
                return (response.playlist.tracks, response.playlist.playSource)
            }
            var tracks = response.playlist.tracks
            // /v6/playlist/detail only carries the first page of tracks.
            let remaining = response.playlist.trackIds.map(\.id).dropFirst(tracks.count)
            for chunk in stride(from: 0, to: remaining.count, by: 500)
                .map({ Array(remaining.dropFirst($0).prefix(500)) }) {
                guard let more = try? await NeteaseAPI.songDetails(ids: chunk) else { break }
                tracks += more.songs
            }
            return (tracks, .playlist(context.id))
        }
    }

    var playbackSession: PlaybackSession? {
        guard let currentTrack else { return nil }
        return PlaybackSession(accountID: playbackAccountID, queue: queue, orderedQueue: activeQueue,
                               currentIndex: currentIndex, currentTrack: currentTrack, playNext: playNextList,
                               source: source, repeatMode: repeatMode.rawValue, shuffled: shuffleEnabled,
                               automaticOrder: false, isFM: isFMMode, progress: progress)
    }

    func resume(_ session: PlaybackSession) throws {
        let accountID = AccountStore.shared.authenticatedAccountID
        try session.validateAccess(accountID: accountID)
        scrobbleIfNeeded(completed: false)
        pause()
        applyPlaybackSession(session)
        startPlaying(session.currentTrack, resumeAt: progress, userInitiated: true)
    }

    private func applyPlaybackSession(_ session: PlaybackSession) {
        if session.isFM, preFMLoopPreference == nil {
            // Restored into FM (kill inside FM, or a synced FM
            // session): the preference FM forced off survives in
            // the preFM keys, or is the standing preference this
            // session is about to override. Captured before the
            // session's own switches land below.
            if let raw = UserDefaults.standard.string(forKey: "player.preFM.repeat"),
               let mode = RepeatMode(rawValue: raw) {
                preFMLoopPreference = (mode, UserDefaults.standard.bool(forKey: "player.preFM.shuffle"))
            } else {
                preFMLoopPreference = (repeatMode, shuffleEnabled)
            }
        }
        queueSessionID = UUID()
        queueDrainedAwaitingAppend = false
        // Materialize a Mac AutoMix order on iOS, which has no AutoMix engine.
        queue = session.automaticOrder ? session.orderedQueue : session.queue
        shuffledQueue = session.shuffled ? session.orderedQueue : []
        shuffleEnabled = session.shuffled
        currentIndex = session.currentIndex
        currentTrack = session.currentTrack
        playbackAccountID = session.accountID
        playNextList = session.playNext
        // The interrupted-song history belongs to the queue it was
        // recorded in; keeping it let previous() jump to a song from
        // the queue this session replaced.
        playNextHistory.removeAll()
        fmAdvancePendingCount = 0
        fmAdvancePendingUserInitiated = false
        resetQishuiContinuation()
        qishuiFeedDrained = false
        source = PlatformMusicAPI.shared.restoredPlaySource(session.source)
        if let mode = RepeatMode(rawValue: session.repeatMode) { repeatMode = mode }
        isFMMode = session.isFM
        fmUpcoming = []
        // Unknown duration (0/NaN metadata) must not clamp the
        // saved position to 0: the resume point is the only
        // record of where the listener was.
        let knownDuration = session.currentTrack.duration
        progress = knownDuration.isFinite && knownDuration > 0
            ? min(max(0, session.progress), knownDuration)
            : max(0, session.progress)
        duration = knownDuration.isFinite && knownDuration > 0 ? knownDuration : 0
        scrobbled = true
    }

    func checkpointPlayback() { samplePlaybackReporting(); persistState() }

    func finishPlaybackReporting() async {
        pause()
        kugouReporter.finish(position: engine.currentPlaybackTime ?? progress, completed: false)
        await kugouReporter.waitForPendingSubmissions(timeout: 3)
    }

    func suspendForAccountChange() {
        cloudHistoryReporter.finish()
        resolveGeneration += 1
        trackResolution?.task.cancel()
        trackResolution = nil
        scrobbled = true
        pause()
        clearEngine()
        releaseCurrentPlaybackResources()
    }

    func resetForMusicAccountChange() {
        // Snapshot before clearing: if this turns out to be the same
        // account logging back in, activateAccount restores it.
        if let session = playbackSession, let accountID = playbackAccountID {
            accountResetSnapshot = (session, recentContexts, [
                "imun:\(accountID)",
                "\(MusicProviderContext.shared.current.rawValue):\(accountID)",
            ])
        } else {
            accountResetSnapshot = nil
        }
        suspendForAccountChange()
        resetQishuiContinuation()
        qishuiFeedDrained = false
        queueSessionID = UUID()
        queueDrainedAwaitingAppend = false
        queue = []; shuffledQueue = []; playNextList = []
        currentTrack = nil; currentIndex = -1
        recentContexts = []; source = .none; fmUpcoming = []
        progress = 0; duration = 0
        isPlaying = false; isBuffering = false
        leaveFMPreferences()
        playNextHistory.removeAll()
        wasPlayingBeforeInterruption = false
        interruptionActive = false
        offlineScan?.cancel(); offlineScan = nil; offlineScanID = UUID(); offlineIssue = nil
        playbackAccountID = nil
        sourceWarmTask?.cancel(); sourceWarmTask = nil
        warmAttempt = nil
        headWarmTask?.cancel(); headWarmTask = nil
        headWarmAttempt = nil
        pendingHeadWarmTracks = nil
        queuePrefetchWindowTrackID = nil
        queuePrefetchNextTrackID = nil
        queuePrefetcher.update(nil)
        headPrefetcher.update(nil)
        showNowPlaying = false
        audioQualityBadgeState = nil
        lyricsLoad?.task.cancel(); lyricsLoad = nil
        lyricsRequestID = UUID(); lyrics = nil
        lyricsSourceLoading = false
        persistState()
        NowPlayingManager.shared.clear()
    }

    private func persistState() {
        lastPlaybackCheckpoint = .now
        let state = PlaybackState(session: playbackSession, recentContexts: recentContexts, audioQualityBadge: audioQualityBadgeState)
        PlaybackStateStorage.save(state, to: Self.stateFileURL)
    }

    private func restoreState() {
        guard let data = try? Data(contentsOf: Self.stateFileURL),
              let state = try? JSONDecoder().decode(PlaybackState.self, from: data)
        else { return }
        // Recents outlive the queue: restore them before any guard
        // that can bail out (account mismatch, empty queue), or the
        // next played track persists an empty list over them and the
        // Dock menu loses its history for good.
        recentContexts = Array((state.recentContexts ?? []).prefix(Self.recentContextsLimit))
        if ImunServerAPI.isConfigured {
            guard let saved = state.session, saved.accountID == ImunServerAPI.shared.userID,
                  (saved.queue + saved.orderedQueue + saved.playNext + [saved.currentTrack]).allSatisfy({ $0.platformSong?.lxPlatform != nil }) else { return }
        }
        if let session = state.session {
            do {
                try session.validate()
                let currentTrack = session.currentTrack
                let isSourceOnly = currentTrack.platformSong?.lxPlatform != nil
                guard isSourceOnly || (currentTrack.platformSong?.source.rawValue ?? "netease") == MusicProviderContext.shared.current.rawValue else { return }
                (session.queue + session.playNext + [currentTrack]).forEach { PlatformMusicAPI.shared.restore($0) }
                applyPlaybackSession(session)
                audioQualityBadgeState = state.audioQualityBadge
                NowPlayingManager.shared.updateMetadata(for: session.currentTrack, duration: duration)
            } catch { ToastCenter.shared.show(error.localizedDescription) }
            return
        }
        guard MusicProviderContext.shared.current == .netease, let legacy = state.legacy, !legacy.queue.isEmpty else { return }
        queueSessionID = UUID()
        queue = legacy.queue
        shuffleEnabled = legacy.shuffle
        if shuffleEnabled {
            shuffledQueue = queue.shuffled()
        }
        if let id = legacy.currentID,
           let idx = activeQueue.firstIndex(where: { $0.id == id }) {
            currentIndex = idx
            currentTrack = activeQueue[idx]
            duration = activeQueue[idx].duration
            NowPlayingManager.shared.updateMetadata(for: activeQueue[idx], duration: duration)
        }
    }

    private static var stateFileURL: URL {
        #if os(tvOS)
        let support = FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("imun/support", isDirectory: true)
        #else
        let support = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("imun", isDirectory: true)
        #endif
        try? FileManager.default.createDirectory(at: support, withIntermediateDirectories: true)
        if ImunServerAPI.isConfigured { return support.appendingPathComponent("imun-player-v2.json") }
        return support.appendingPathComponent("player-state.json")
    }
}
#endif

#if os(iOS) || os(tvOS)
import os
private let zzLog = Logger(subsystem: "top.anyther.imun.zz", category: "seek")
func zzTrace(_ m: String) { zzLog.notice("ZZ \(m, privacy: .public)") }
#endif
