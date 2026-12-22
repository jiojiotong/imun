// SPDX-License-Identifier: GPL-3.0-only
// Adapted from MeloX a41ea0e1 (GPL-3.0-only). See ThirdPartyNotices/MeloX.md.
#if os(iOS) || os(tvOS) || CODA_STREAMING_TESTS
@preconcurrency import AVFoundation
import Combine

enum AudioPlaybackState: Equatable { case idle, loading, paused, playing }

/// Load failure is reported exactly once, through the load result:
/// `onFailure` only fires for a stream that had already loaded, so
/// the caller never races a delegate retry against its own fallback
/// for the same failure. A `false` result with the caller's
/// generation still current is a failure; superseded loads also
/// return false but their generation has moved on.

@MainActor
final class AudioPlaybackDeck: NSObject, @preconcurrency AudioPlayerDelegate {
    var onStateChanged: (() -> Void)?
    var onSeekCompleted: (() -> Void)?
    var onEnded: (() -> Void)?
    var onFailure: ((Error) -> Void)?

    /// True only after the underlying playback engine reports natural EOF.
    /// Manual pause, interruptions and route changes leave this false.
    private(set) var endedNaturally = false

    private(set) var state: AudioPlaybackState = .idle
    private(set) var itemIdentifier: Int?
    private(set) var itemID: UUID?
    private(set) var error: Error?
    private(set) var channelCount: AVAudioChannelCount = 2
    private var player: AudioPlayer?
    private var loadContinuation: CheckedContinuation<Bool, Never>?
    private var loadTimeoutTask: Task<Void, Never>?
    /// A load that neither plays nor errors within this window is a
    /// failure, not a permanent spinner.
    static let loadTimeout: Duration = .seconds(15)
    private var source: URL?
    private var finishedPosition: TimeInterval?
    private var currentEntryID: AudioEntryId?
    private var initialSeek: TimeInterval?
    private var isSeeking = false
    private var wantsPlayback = false
    private var playbackRate: Float = 1
    private var outputVolume: Float = 1
    var httpDataSink: ((HTTPAudioDataChunk) -> Void)?
    var sampleSink: ((AVAudioPCMBuffer) -> Void)?
    private var equalizerObservation: AnyCancellable?
    private var soundEffectObservation: AnyCancellable?

    override init() {
        super.init()
        equalizerObservation = EqualizerSettings.shared.$configuration
            .sink { [weak self] configuration in
                MainActor.assumeIsolated {
                    _ = self?.player?.applyEqualizer(configuration)
                }
            }
        soundEffectObservation = SoundEffectSettings.shared.$configuration
            .sink { [weak self] configuration in
                MainActor.assumeIsolated {
                    _ = self?.player?.applySoundEffect(configuration)
                }
            }
    }

    var hasCurrentItem: Bool { itemID != nil }
    /// Whether a seek (or the initial seek of a load) is still
    /// waiting for its data. The service settles a pending seek
    /// whose completion the deck will never report from this.
    var seekInFlight: Bool { isSeeking }
    var sourceURL: URL? { source }
    var isReady: Bool { state == .playing || state == .paused }
    var currentPlaybackTime: TimeInterval? {
        guard let player, !isSeeking, initialSeek == nil else { return nil }
        let raw = finishedPosition ?? player.progress
        return raw.isFinite ? max(raw, 0) : nil
    }
    func playbackDuration(referenceDuration: TimeInterval) -> TimeInterval? {
        Self.validatedDuration(player?.exactDuration, referenceDuration: referenceDuration)
    }

    /// Some external streams contain bogus packet/frame counts. Even a parser's
    /// "exact" duration must agree with the catalog before replacing its clock.
    /// Shorter media remains valid (for example a 30-second preview).
    static func validatedDuration(_ duration: TimeInterval?, referenceDuration: TimeInterval) -> TimeInterval? {
        guard let duration, duration.isFinite, duration > 0 else { return nil }
        // A 1e308 "exact" duration with no reference was trusted.
        if duration > 86_400 { return nil }
        if referenceDuration.isFinite, referenceDuration > 0,
           duration > referenceDuration + max(30, referenceDuration * 0.2) {
            return nil
        }
        return duration
    }
    /// Positions entering the deck: a plain lower-bound clamp
    /// passes NaN through (every comparison is false) and lets
    /// infinity reach the decoder's seek; both stall the load
    /// instead of failing it. Non-finite means the start.
    static func sanitizedPosition(_ seconds: TimeInterval) -> TimeInterval {
        seconds.isFinite ? max(seconds, 0) : 0
    }

    /// Start/underrun cushions for a load. The caller passes the
    /// 8s floor for local files (cannot underrun on a network)
    /// and a deep buffer for remote streams. Remote used to
    /// start on 0.3s of audio: the CDN's first burst sounded
    /// instantly, then its sustained rate (shared with the
    /// prefetch fill opening seconds in) drained the cushion
    /// and the song played two seconds, stalled, played,
    /// stalled. A remote start now waits for 2s of audio --
    /// on a fast CDN that arrives in well under a second of
    /// wall time -- and an underrun resume waits for half the
    /// buffer (capped), one real pause instead of a stutter
    /// cycle. Local files keep the snappy floor.
    static func bufferingPlan(bufferDuration: TimeInterval)
        -> (startSeconds: Double, seekGraceSeconds: Double, underrunSeconds: Int) {
        guard bufferDuration.isFinite, bufferDuration > 8 else {
            return (0.3, 0.1, 2)
        }
        return (2, 0.5, min(8, max(5, Int(bufferDuration / 2))))
    }
    var rate: Float {
        get { state == .playing ? playbackRate : 0 }
        set {
            // Negative/NaN rate used to clamp to 0.25/1 and start
            // playback; only a positive finite rate means play.
            if !(newValue.isFinite && newValue > 0) { pause() }
            else {
                let clamped = min(max(newValue, 0.25), 4)
                playbackRate = clamped
                player?.rate = clamped
                play()
            }
        }
    }
    var volume: Float {
        get { outputVolume }
        set {
            outputVolume = newValue.isFinite ? min(max(newValue, 0), 1) : 0
            if isReady { player?.volume = outputVolume }
        }
    }

    /// - Parameter probedFormat: outer nil = not probed yet (the
    ///   deck probes here); `.some(nil)` = probed, no format --
    ///   use the default without probing a second time. The
    ///   player probes once for format + duration together and
    ///   hands the format down, instead of the deck re-fetching
    ///   the same metadata serially after it.
    func load(_ source: URL, identifier: Int? = nil,
              startAt: TimeInterval = 0, autoplay: Bool = false, bufferDuration: TimeInterval = 8,
              probedFormat: AVAudioFormat?? = nil) async -> Bool {
        clear()
        endedNaturally = false
        let deadline = ContinuousClock.now + Self.loadTimeout
        let id = UUID()
        itemID = id
        itemIdentifier = identifier
        self.source = source
        wantsPlayback = autoplay
        initialSeek = Self.sanitizedPosition(startAt)
        isSeeking = true
        transition(to: .loading)
        let format: AVAudioFormat?
        if let probedFormat {
            format = probedFormat
        } else {
            format = await AudioPlaybackFormat.load(from: source)
        }
        guard itemID == id, !Task.isCancelled else { return false }
        // NaN/inf/huge bufferDuration trapped the Int() below.
        let bufferDuration = bufferDuration.isFinite
            ? min(max(bufferDuration, 8), 60) : 8
        let plan = Self.bufferingPlan(bufferDuration: bufferDuration)
        let player = AudioPlayer(
            configuration: AudioPlayerConfiguration(
                bufferSizeInSeconds: bufferDuration,
                secondsRequiredToStartPlaying: plan.startSeconds,
                gracePeriodAfterSeekInSeconds: plan.seekGraceSeconds,
                secondsRequiredToStartPlayingAfterBufferUnderrun: plan.underrunSeconds),
            outputFormat: format, httpDataSink: httpDataSink)
        self.player = player
        player.applyEqualizer(EqualizerSettings.shared.configuration)
        player.applySoundEffect(SoundEffectSettings.shared.configuration)
        channelCount = format?.channelCount ?? 2
        player.volume = 0
        player.delegate = self
        if let sampleSink {
            player.frameFiltering.add(entry: "coda.spectrum") { buffer, _ in sampleSink(buffer) }
        }
        return await withTaskCancellationHandler {
            await withCheckedContinuation { continuation in
                loadContinuation = continuation
                loadTimeoutTask?.cancel()
                loadTimeoutTask = Task { @MainActor [weak self] in
                    // 15s from load entry, format probe included.
                    try? await Task.sleep(until: deadline, clock: .continuous)
                    guard !Task.isCancelled, let self, self.itemID == id,
                          self.loadContinuation != nil else { return }
                    self.failLoad(id: id, error: URLError(.timedOut))
                }
                player.play(url: source)
            }
        } onCancel: {
            Task { @MainActor [weak self] in
                guard let self, self.itemID == id else { return }
                self.loadTimeoutTask?.cancel()
                self.loadTimeoutTask = nil
                self.loadContinuation?.resume(returning: false)
                self.loadContinuation = nil
                // A cancelled load must not keep decoding and then
                // start sounding when it settles: nobody owns it.
                self.wantsPlayback = false
                self.isSeeking = false
                self.retirePlayer()
                self.transition(to: .paused)
            }
        }
    }

    /// Tears a replaced player down off the main actor. Stopping
    /// is `serializationQueue.sync` plus engine/hardware stop and
    /// deinit, all of which used to run on the main thread on
    /// every track change; rapid skips stacked several engine
    /// teardowns against render callbacks waiting on the same
    /// queue and froze the UI for seconds. The delegate is
    /// detached and the output muted first, so nothing sounds or
    /// reports back while the serial teardown queue drains; the
    /// capture keeps the player (and the buffers its render
    /// callback reads) alive until the stop completes.
    private static let teardownQueue = DispatchQueue(
        label: "top.anyther.imun.deck-teardown", qos: .userInitiated)

    private func retirePlayer() {
        guard let old = player else { return }
        player = nil
        old.delegate = nil
        old.volume = 0
        Self.teardownQueue.async {
            old.stop()
        }
    }

    /// Settles a load as failed: the player is detached first so a
    /// late delegate event cannot also report the same failure
    /// through `onFailure` (the double-path race).
    private func failLoad(id: UUID, error: Error) {
        guard itemID == id, let continuation = loadContinuation else { return }
        loadContinuation = nil
        loadTimeoutTask?.cancel()
        loadTimeoutTask = nil
        self.error = error
        isSeeking = false
        wantsPlayback = false
        retirePlayer()
        transition(to: .paused)
        continuation.resume(returning: false)
    }

    private func settleLoad(_ result: Bool) {
        loadTimeoutTask?.cancel()
        loadTimeoutTask = nil
        loadContinuation?.resume(returning: result)
        loadContinuation = nil
    }

    func play() {
        wantsPlayback = true
        #if os(iOS) || os(tvOS)
        zzTrace("deck.play playerState=\(String(describing: player?.state)) progress=\(String(describing: player?.progress))")
        #endif
        if player?.state == .stopped { seek(to: 0) }
        player?.resume()
        // resume() can fail while the system audio session is unavailable.
        // Only report playing once the underlying player is actually
        // playing: resuming into a rebuffering / waiting-for-seek
        // state reported `.playing` here, which cleared the
        // service's buffering flag, published a lock-screen rate
        // of 1 over silence, and handed the stall to the
        // frozen-clock watchdog instead of the buffering one.
        if isReady, let player {
            switch player.state {
            case .playing: transition(to: .playing)
            case .bufferring, .running: transition(to: .loading)
            case .ready, .paused, .stopped, .error, .disposed: break
            }
        }
    }

    func play(atRate rate: Float) { self.rate = rate }

    func pause() {
        // Intent first: a load still in flight settles paused
        // (state handler checks wantsPlayback) instead of starting
        // to play into an interruption.
        wantsPlayback = false
        // A muted seek keeps decoding until it can settle at the requested sample.
        if !isSeeking {
            player?.pause()
            if hasCurrentItem { transition(to: .paused) }
        }
    }

    func seek(to seconds: TimeInterval) {
        // Still loading: retarget the initial seek the deck applies
        // when playback starts, instead of seeking a player that has
        // not started (which lost the target or restarted buffering).
        if loadContinuation != nil {
            initialSeek = Self.sanitizedPosition(seconds)
            return
        }
        guard let player else { initialSeek = Self.sanitizedPosition(seconds); return }
        isSeeking = true
        finishedPosition = nil
        endedNaturally = false
        player.volume = 0
        transition(to: .loading)
        if player.state == .stopped, let source {
            initialSeek = Self.sanitizedPosition(seconds)
            currentEntryID = nil
            player.play(url: source)
            return
        }
        player.seek(to: Self.sanitizedPosition(seconds))
        player.resume()
    }

    /// Abandons a seek that never arrived (paused seek stall):
    /// pause the muted decoding and report paused. The player's
    /// seek request itself stays, so a later play resumes
    /// toward the same target instead of the pre-seek position.
    func cancelSeek() {
        guard isSeeking else { return }
        isSeeking = false
        wantsPlayback = false
        player?.pause()
        player?.volume = outputVolume
        if hasCurrentItem { transition(to: .paused) }
    }

    func clear() {
        itemID = nil
        itemIdentifier = nil
        source = nil
        finishedPosition = nil
        currentEntryID = nil
        endedNaturally = false
        retirePlayer()
        initialSeek = nil
        isSeeking = false
        wantsPlayback = false
        playbackRate = 1
        error = nil
        settleLoad(false)
        transition(to: .idle)
    }

    private func transition(to newState: AudioPlaybackState) {
        guard state != newState else { return }
        state = newState
        onStateChanged?()
    }

    func audioPlayerDidStartPlaying(player: AudioPlayer, with entryId: AudioEntryId) {
        guard player === self.player else { return }
        currentEntryID = entryId
        guard let target = initialSeek else { return }
        initialSeek = nil
        player.seek(to: target)
    }

    func audioPlayerStateChanged(player: AudioPlayer,
                                 with newState: AudioPlayerState, previous: AudioPlayerState) {
        guard player === self.player else { return }
        switch newState {
        case .playing:
            guard initialSeek == nil, !player.isSeeking, player.state == .playing else { return }
            let completedSeek = isSeeking
            isSeeking = false
            if !wantsPlayback { player.pause() }
            player.volume = outputVolume
            transition(to: wantsPlayback ? .playing : .paused)
            settleLoad(true)
            if completedSeek { onSeekCompleted?() }
        case .bufferring, .running:
            transition(to: .loading)
        case .paused:
            if !isSeeking { transition(to: .paused) }
        case .ready, .stopped, .error, .disposed:
            break
        }
    }

    func audioPlayerDidFinishPlaying(player: AudioPlayer, entryId: AudioEntryId,
                                     stopReason: AudioPlayerStopReason, progress: Double, duration: Double) {
        #if os(iOS) || os(tvOS)
        zzTrace("deck.didFinish reason=\(stopReason) progress=\(progress) duration=\(duration) same=\(player === self.player) entryMatch=\(currentEntryID == entryId)")
        #endif
        guard player === self.player, currentEntryID == entryId else { return }
        // A finish that is not EOF used to be swallowed whole: no
        // state change, no failure, the deck froze at 0:00 and
        // neither watchdog could see it. An error finish is a
        // failure like any other; userAction/disposed are our own
        // teardown racing back and stay silent.
        guard stopReason == .eof else {
            if stopReason == .error {
                if loadContinuation != nil, let id = itemID {
                    failLoad(id: id, error: URLError(.cannotDecodeContentData))
                } else {
                    isSeeking = false
                    wantsPlayback = false
                    transition(to: .paused)
                    onFailure?(URLError(.cannotDecodeContentData))
                }
            }
            return
        }
        // EOF before the load settled is a load failure (a notice or
        // truncated file), reported once through the load result;
        // only a loaded item ends through `onEnded`.
        if loadContinuation != nil, let id = itemID {
            failLoad(id: id, error: URLError(.cannotDecodeContentData))
            return
        }
        endedNaturally = true
        finishedPosition = progress.isFinite ? max(progress, 0) : nil
        isSeeking = false
        wantsPlayback = false
        transition(to: .paused)
        onEnded?()
    }
    func audioPlayerUnexpectedError(player: AudioPlayer, error: AudioPlayerError) {
        guard player === self.player else { return }
        // During load the result is the single failure path; after
        // load, `onFailure` is.
        if loadContinuation != nil, let id = itemID {
            failLoad(id: id, error: error)
            return
        }
        self.error = error
        isSeeking = false
        wantsPlayback = false
        transition(to: .paused)
        onFailure?(error)
    }
    func audioPlayerDidFinishBuffering(player: AudioPlayer, with entryId: AudioEntryId) {}
    func audioPlayerDidCancel(player: AudioPlayer, queuedItems: [AudioEntryId]) {}
    func audioPlayerDidReadMetadata(player: AudioPlayer, metadata: [String: String]) {}
}

#endif
