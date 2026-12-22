#if os(iOS) || os(tvOS) || CODA_STREAMING_TESTS
//
//  Created by Dimitrios Chatzieleftheriou on 01/06/2020.
//  Copyright © 2020 Decimal. All rights reserved.
//

import AVFoundation
import AudioToolbox
import CoreAudio

open class AudioPlayer {
    public weak var delegate: AudioPlayerDelegate?

    public var muted: Bool {
        get { playerContext.muted.value }
        set { playerContext.muted.write { $0 = newValue } }
    }

    /// The volume of the audio
    ///
    /// Defaults to 1.0. Valid ranges are 0.0 to 1.0
    /// The value is restricted from 0.0 to 1.0
    public var volume: Float {
        get { audioEngine.mainMixerNode.outputVolume }
        set { audioEngine.mainMixerNode.outputVolume = newValue.isFinite ? min(1.0, max(0.0, newValue)) : 0 }
    }

    /// The playback rate of the player.
    ///
    /// The default value is 1.0. Valid ranges are 1/32 to 32.0
    ///
    /// **NOTE:** Setting this to a value of more than `1.0` while playing a live broadcast stream would
    /// result in the audio being exhausted before it could fetch new data.
    public var rate: Float {
        get { rateNode.rate }
        set { rateNode.rate = newValue.isFinite ? min(32.0, max(1.0 / 32.0, newValue)) : 1.0 }
    }

    /// The player's current state.
    public var state: AudioPlayerState {
        playerContext.state.value
    }

    /// Indicates the reason that the player stopped.
    public var stopReason: AudioPlayerStopReason {
        playerContext.stopReason.value
    }

    /// The duration of the audio, in seconds.
    ///
    /// **NOTE** In live audio playback this will be `0.0`
    ///
    /// - Returns: A `Double` value indicating the total duration.
    public var duration: Double {
        guard playerContext.internalState != .pendingNext else { return 0 }
        playerContext.entriesLock.lock()
        let playingEntry = playerContext.audioPlayingEntry
        playerContext.entriesLock.unlock()
        guard let entry = playingEntry else { return 0 }

        let entryDuration = entry.duration()
        guard entryDuration.isFinite, entryDuration > 0 else { return 0 }
        let progress = self.progress
        if entryDuration < progress {
            return progress
        }
        return entryDuration
    }

    /// Duration derived from valid frame or packet counts, without bitrate estimates.
    /// Returns zero until the stream supplies an exact duration.
    public var exactDuration: Double {
        guard playerContext.internalState != .pendingNext else { return 0 }
        playerContext.entriesLock.lock()
        let entry = playerContext.audioPlayingEntry
        playerContext.entriesLock.unlock()
        let exact = entry?.duration(allowEstimate: false) ?? 0
        return exact.isFinite && exact > 0 ? exact : 0
    }

    /// The progress of the audio playback, in seconds.
    public var progress: Double {
        guard playerContext.internalState != .pendingNext else { return 0 }
        playerContext.entriesLock.lock()
        let playingEntry = playerContext.audioPlayingEntry
        playerContext.entriesLock.unlock()
        guard let entry = playingEntry else { return 0 }
        entry.seekRequest.lock.lock()
        let seekRequested = entry.seekRequest.requested
        let seekTime = entry.seekRequest.time
        entry.seekRequest.lock.unlock()
        let raw = seekRequested ? seekTime : entry.progress
        return raw.isFinite ? max(raw, 0) : 0
    }

    /// The number of audio frames that have been played
    /// True until the source has been repositioned and decoded audio is ready.
    public var isSeeking: Bool {
        playerContext.entriesLock.lock()
        let entry = playerContext.audioPlayingEntry
        playerContext.entriesLock.unlock()
        let requested = entry?.seekRequest.lock.withLock { entry?.seekRequest.requested ?? false } ?? false
        return requested || playerContext.internalState == .waitingForDataAfterSeek
    }

    public var renderingAlgorithm: AVAudio3DMixingRenderingAlgorithm {
        get { audioEngine.mainMixerNode.renderingAlgorithm }
        set { audioEngine.mainMixerNode.renderingAlgorithm = newValue }
    }

    public var framesPlayed: Int {
        guard playerContext.internalState != .pendingNext else { return 0 }
        playerContext.entriesLock.lock()
        let playingEntry = playerContext.audioPlayingEntry
        playerContext.entriesLock.unlock()
        guard let entry = playingEntry else { return 0 }
        return entry.framesPlayed
    }

    public private(set) var customAttachedNodes = [AVAudioNode]()

    /// The current configuration of the player.
    public let configuration: AudioPlayerConfiguration

    /// A Boolean value that indicates whether the audio engine is running.
    /// `true` if the engine is running, otherwise, `false`
    public var isEngineRunning: Bool { audioEngine.isRunning }

    /// The `AVAudioMixerNode` as created by the underlying audio engine
    public var mainMixerNode: AVAudioMixerNode {
        audioEngine.mainMixerNode
    }

    public var frameFiltering: FrameFiltering {
        frameFilterProcessor
    }

    /// An `AVAudioFormat` object for the canonical audio stream
    private var outputAudioFormat: AVAudioFormat = .init(commonFormat: .pcmFormatFloat32, sampleRate: 44100.0, channels: 2, interleaved: true)!

    /// Keeps track of the player's state before being paused.
    private var stateBeforePaused: InternalState = .initial

    /// The underlying `AVAudioEngine` object
    private let audioEngine: AVAudioEngine
    /// An `AVAudioUnit` object that represents the audio player
    private(set) var player = AVAudioUnit()
    /// An `AVAudioUnitTimePitch` that controls the playback rate of the audio engine
    private let rateNode = AVAudioUnitTimePitch()
    /// Ten-band user equalizer in the fixed output chain.
    private let equalizer = AVAudioUnitEQ(numberOfBands: EqualizerConfiguration.bandCount)
    /// Ten-band tone EQ for the selected sound effect, independent of the
    /// user's graphic equalizer so both can be active at once.
    private let effectEqualizer = AVAudioUnitEQ(numberOfBands: EqualizerConfiguration.bandCount)
    private let reverb = AVAudioUnitReverb()
    private let delay = AVAudioUnitDelay()
    /// Mixer pan is used by the headphone-oriented 8D preset.
    private let effectMixer = AVAudioMixerNode()
    private var loadedReverbPreset: SoundEffectReverb?
    private var panTask: Task<Void, Never>?
    /// 8D pan phase, kept across intensity edits: restarting the
    /// task used to reset elapsed to 0, snapping the image to
    /// center on every slider tick.
    private var panElapsed: Double = 0
    /// Transparent safety limiter at the end of the chain so boosted tone
    /// curves, the user equalizer and reverb tails cannot clip the output.
    private let limiter: AVAudioUnitEffect = {
        let description = AudioComponentDescription(
            componentType: kAudioUnitType_Effect,
            componentSubType: kAudioUnitSubType_PeakLimiter,
            componentManufacturer: kAudioUnitManufacturer_Apple,
            componentFlags: 0, componentFlagsMask: 0)
        let limiter = AVAudioUnitEffect(audioComponentDescription: description)
        AudioUnitSetParameter(limiter.audioUnit, kLimiterParam_AttackTime,
                              kAudioUnitScope_Global, 0, 0.001, 0)
        AudioUnitSetParameter(limiter.audioUnit, kLimiterParam_DecayTime,
                              kAudioUnitScope_Global, 0, 0.05, 0)
        AudioUnitSetParameter(limiter.audioUnit, kLimiterParam_PreGain,
                              kAudioUnitScope_Global, 0, 0, 0)
        return limiter
    }()

    /// An object representing the context of the audio render.
    /// Holds the audio buffer and in/out lists as required by the audio rendering
    private let rendererContext: AudioRendererContext
    /// An object representing the context of the player.
    /// Holds the player's state, current playing and reading entries.
    private let playerContext: AudioPlayerContext

    private let fileStreamProcessor: AudioFileStreamProcessor
    private let playerRenderProcessor: AudioPlayerRenderProcessor
    private let frameFilterProcessor: FrameFilterProcessor

    private let serializationQueue: DispatchQueue
    public let sourceQueue: DispatchQueue

    private let entryProvider: AudioEntryProviding

    var entriesQueue: PlayerQueueEntries

    public init(configuration: AudioPlayerConfiguration = .default, outputFormat: AVAudioFormat? = nil,
                httpDataSink: ((HTTPAudioDataChunk) -> Void)? = nil) {
        if let outputFormat { self.outputAudioFormat = outputFormat }
        self.configuration = configuration.normalizeValues()
        let engine = AVAudioEngine()
        audioEngine = engine
        rendererContext = AudioRendererContext(configuration: configuration, outputAudioFormat: outputAudioFormat)
        playerContext = AudioPlayerContext()
        entriesQueue = PlayerQueueEntries()

        serializationQueue = DispatchQueue(label: "streaming.core.queue", qos: .userInitiated)
        sourceQueue = DispatchQueue(label: "source.queue", qos: .default)

        entryProvider = AudioEntryProvider(
            networkingClient: NetworkingClient(httpDataSink: httpDataSink),
            underlyingQueue: sourceQueue,
            outputAudioFormat: outputAudioFormat
        )

        fileStreamProcessor = AudioFileStreamProcessor(
            playerContext: playerContext,
            rendererContext: rendererContext,
            outputAudioFormat: outputAudioFormat.basicStreamDescription
        )

        playerRenderProcessor = AudioPlayerRenderProcessor(
            playerContext: playerContext,
            rendererContext: rendererContext,
            outputAudioFormat: outputAudioFormat.basicStreamDescription
        )

        frameFilterProcessor = FrameFilterProcessor(
            mixerNodeProvider: {
                engine.mainMixerNode
            }
        )
        configPlayerContext()
        configPlayerNode()
        configureEqualizer()
        configureSoundEffects()
        setupEngine()
    }

    /// Configures the ten fixed bands once. Gains are applied live through
    /// `applyEqualizer(_:)` without touching the engine graph.
    private func configureEqualizer() {
        configureBands(equalizer)
        equalizer.globalGain = 0
        equalizer.bypass = true
    }

    /// Configures the effect units once, all transparent until a sound
    /// effect is selected.
    private func configureSoundEffects() {
        configureBands(effectEqualizer)
        effectEqualizer.globalGain = 0
        effectEqualizer.bypass = true
        reverb.loadFactoryPreset(.mediumHall)
        loadedReverbPreset = .mediumHall
        reverb.wetDryMix = 0
        reverb.bypass = true
        delay.delayTime = 0.025
        delay.feedback = 0
        delay.lowPassCutoff = 9_000
        delay.wetDryMix = 0
        delay.bypass = true
    }

    private func configureBands(_ node: AVAudioUnitEQ) {
        for (index, band) in node.bands.enumerated() {
            guard index < EqualizerConfiguration.frequencies.count else { break }
            band.frequency = EqualizerConfiguration.frequencies[index]
            band.filterType = .parametric
            band.bandwidth = 1.0
            band.gain = 0
            band.bypass = false
        }
    }

    /// Applies user equalizer values to the live audio chain.
    func applyEqualizer(_ configuration: EqualizerConfiguration) {
        // Configuration fields are mutable; clamp at the unit so a
        // directly-mutated value cannot push a band past the
        // documented ±12 dB (AVAudioUnitEQ itself allows far more).
        let gains = EqualizerConfiguration.normalizedGains(configuration.gains)
        for (index, band) in equalizer.bands.enumerated() {
            guard index < gains.count else { break }
            band.gain = gains[index]
        }
        equalizer.globalGain = EqualizerConfiguration.clampedPreamp(configuration.preamp)
        equalizer.bypass = !configuration.enabled
    }

    /// Applies the selected sound effect to the live audio chain. `intensity`
    /// scales wet mixes and tone gains together, so 0 is fully transparent.
    func applySoundEffect(_ configuration: SoundEffectConfiguration) {
        let profile = configuration.preset.profile
        let level = SoundEffectConfiguration.clampedIntensity(configuration.intensity)
        // Profile fields are mutable; min/max pass NaN through to
        // the AU parameters, which silences the chain.
        func finite(_ v: Float, _ range: ClosedRange<Float>) -> Float {
            v.isFinite ? max(range.lowerBound, min(range.upperBound, v)) : 0
        }
        for (index, band) in effectEqualizer.bands.enumerated() {
            guard index < profile.toneGains.count else { break }
            band.gain = finite(profile.toneGains[index], -12...12) * level
        }
        effectEqualizer.globalGain = finite(profile.tonePreamp, -12...6) * level
        let hasTone = profile.toneGains.contains { abs($0) > 0.001 } || abs(profile.tonePreamp) > 0.001
        effectEqualizer.bypass = !hasTone || level <= 0.001
        if profile.reverb != .none, loadedReverbPreset != profile.reverb {
            reverb.loadFactoryPreset(profile.reverb.avPreset)
            loadedReverbPreset = profile.reverb
        }
        reverb.wetDryMix = finite(profile.reverbWetDryMix, 0...100) * level
        reverb.bypass = profile.reverb == .none || profile.reverbWetDryMix <= 0.001 || level <= 0.001
        delay.delayTime = Double(finite(profile.delayTime, 0...2))
        delay.feedback = finite(profile.delayFeedback, -100...100) * level
        delay.wetDryMix = finite(profile.delayWetDryMix, 0...100) * level
        delay.bypass = profile.delayWetDryMix <= 0.001 || profile.delayTime <= 0.001 || level <= 0.001
        configurePan(depth: finite(profile.panDepth, 0...1) * level, rateHz: finite(profile.panRateHz, 0...0.2))
    }

    private func configurePan(depth: Float, rateHz: Float) {
        panTask?.cancel()
        guard depth.isFinite, depth > 0.001, rateHz > 0, rateHz.isFinite else {
            panElapsed = 0
            effectMixer.pan = 0
            return
        }
        let interval = UInt64(max(0.02, min(0.08, 1.0 / Double(rateHz * 24))) * 1_000_000_000)
        panTask = Task { @MainActor [weak self] in
            var elapsed = self?.panElapsed ?? 0
            var lastTick = ContinuousClock.now
            while !Task.isCancelled {
                let now = ContinuousClock.now
                let components = lastTick.duration(to: now).components
                lastTick = now
                // Only sounding time advances the pan phase, so a
                // pause does not teleport the image on resume.
                if self?.state == .playing {
                    elapsed += Double(components.seconds)
                        + Double(components.attoseconds) / 1_000_000_000_000_000_000
                    // Wrap by period: unbounded elapsed lost sin()
                    // precision over days and jumped phase when the
                    // rate changed.
                    let period = 1.0 / Double(rateHz)
                    if period.isFinite, period > 0 {
                        elapsed = elapsed.truncatingRemainder(dividingBy: period)
                    }
                    self?.panElapsed = elapsed
                }
                // Paused/stopped: hold position and wake rarely
                // instead of spinning at render rate forever while
                // an 8D preset merely stays selected.
                guard let self, self.state == .playing else {
                    try? await Task.sleep(for: .seconds(1))
                    continue
                }
                let pan = Double(sin(elapsed * Double(rateHz) * 2 * .pi)) * Double(min(depth, 1))
                self.effectMixer.pan = Float(max(-1, min(1, pan)))
                try? await Task.sleep(nanoseconds: interval)
            }
        }
    }

    deinit {
        panTask?.cancel()
        // A quick track change can release this player right after a pass on
        // `sourceQueue` restarted its output. Stop every render path before
        // freeing the buffers the render callback reads.
        audioEngine.stop()
        if let unit = outputUnit {
            unit.stopHardware()
            unit.outputProvider = nil
        }
        playerContext.audioReadingEntry?.delegate = nil
        playerContext.audioReadingEntry?.close()
        playerContext.audioPlayingEntry?.close()
        fileStreamProcessor.closeFileStreamIfNeeded()
        clearQueue()
        rendererContext.clean()
    }

    /// The output unit, or nil while it failed to instantiate.
    private var outputUnit: AUAudioUnit? { player.auAudioUnit as AUAudioUnit? }

    // MARK: Public

    /// Starts the audio playback for the given URL
    ///
    /// - parameter url: A `URL` specifying the audio context to be played
    public func play(url: URL) {
        play(url: url, headers: [:])
    }

    /// Starts the audio playback for the given URL
    ///
    /// - parameter url: A `URL` specifying the audio context to be played.
    /// - parameter headers: A `Dictionary` specifying any additional headers to be pass to the network request.
    public func play(url: URL, headers: [String: String]) {
        let audioEntry = entryProvider.provideAudioEntry(url: url, headers: headers)
        play(audioEntry: audioEntry)
    }
    
    /// Starts the audio playback for the given URL
    ///
    /// - parameter url: A `URL` specifying the audio context to be played.
    /// - parameter httpMethod: A `String` specifying the HTTP method to use (e.g. "GET", "POST").
    /// - parameter httpBody: A "Data" specifying the HTTP request body, if any.
    /// - parameter headers: A `Dictionary` specifying any additional headers to be pass to the network request.
    public func play(url: URL, httpMethod: String?, httpBody: Data?, headers: [String: String]) {
        let audioEntry = entryProvider.provideAudioEntry(url: url, httpMethod: httpMethod, httpBody: httpBody, headers: headers)
        play(audioEntry: audioEntry)
    }

    /// Starts the audio playback for the supplied stream
    ///
    /// - parameter source: A `CoreAudioStreamSource` that will providing streaming data
    /// - parameter entryId: A `String` that provides a unique id for this item
    /// - parameter format: An `AVAudioFormat` the format of this audio source
    public func play(source: CoreAudioStreamSource, entryId: String, format: AVAudioFormat) {
        let audioEntry = AudioEntry(source: source, entryId: AudioEntryId(id: entryId), outputAudioFormat: format)
        play(audioEntry: audioEntry)
    }

    private func play(audioEntry: AudioEntry) {
        audioEntry.delegate = self

        checkRenderWaitingAndNotifyIfNeeded()
        serializationQueue.sync {
            #if os(iOS) || os(tvOS)
            // First actual playback activates the session (the
            // player service only sets the category at launch).
            try? AVAudioSession.sharedInstance().setActive(true)
            #endif
            clearQueue()
            entriesQueue.enqueue(item: audioEntry, type: .upcoming)
            playerContext.setInternalState(to: .pendingNext)
            do {
                try self.startEngineIfNeeded()
            } catch {
                self.raiseUnexpected(error: .audioSystemError(.engineFailure))
            }
        }

        sourceQueue.async { [weak self] in
            guard let self = self else { return }
            self.processSource()
        }
    }

    public func playNextInQueue() {
        checkRenderWaitingAndNotifyIfNeeded()
        serializationQueue.sync {
            if entriesQueue.count(for: .upcoming) > 0 {
                playerContext.setInternalState(to: .pendingNext)
            }
            do {
                try self.startEngineIfNeeded()
            } catch {
                self.raiseUnexpected(error: .audioSystemError(.engineFailure))
            }
        }

        sourceQueue.async { [weak self] in
            guard let self = self else { return }
            self.processSource()
        }
    }

    /// Queues the specified URL
    ///
    /// - Parameter url: A `URL` specifying the audio content to be played.
    public func queue(url: URL) {
        queue(url: url, headers: [:])
    }

    /// Queues the specified URLs
    ///
    /// - Parameter url: A `URL` specifying the audio content to be played.
    public func queue(urls: [URL]) {
        queue(urls: urls, headers: [:])
    }

    public func queue(url: URL, after afterUrl: URL) {
        queue(url: url, headers: [:], after: afterUrl)
    }

    /// Queues the specified audio stream
    ///
    /// - parameter source: A `CoreAudioStreamSource` that will providing streaming data
    /// - parameter entryId: A `String` that provides a unique id for this item
    /// - parameter format: An `AVAudioFormat` the format of this audio source
    public func queue(source: CoreAudioStreamSource, entryId: String, format: AVAudioFormat) {
        let audioEntry = AudioEntry(source: source, entryId: AudioEntryId(id: entryId), outputAudioFormat: format)
        queue(audioEntry: audioEntry)
    }

    public func removeFromQueue(url: URL) {
        var shouldStop = false
        serializationQueue.sync {
            if let item = entriesQueue.items(type: .upcoming).first(where: { $0.id.id == url.absoluteString }) {
                entriesQueue.remove(item: item, type: .upcoming)
                shouldStop = playerContext.audioPlayingEntry?.id.id == item.id.id
            }
        }
        // stop() re-enters serializationQueue.sync; calling it
        // inside the sync above deadlocked on a queued duplicate
        // of the playing entry.
        if shouldStop { stop(clearQueue: false) }
        checkRenderWaitingAndNotifyIfNeeded()
        sourceQueue.async { [weak self] in
            self?.processSource()
        }
    }

    /// Queues the specified URL
    ///
    /// - Parameter url: A `URL` specifying the audio content to be played.
    /// - parameter headers: A `Dictionary` specifying any additional headers to be pass to the network request.
    public func queue(url: URL, headers: [String: String], after afterUrl: URL? = nil) {
        let audioEntry = entryProvider.provideAudioEntry(url: url, headers: headers)
        queue(audioEntry: audioEntry, after: afterUrl)
    }

    /// Queues the specified URLs
    ///
    /// - Parameter url: A array of `URL`s specifying the audio content to be played.
    /// - parameter headers: A `Dictionary` specifying any additional headers to be pass to the network request.
    public func queue(urls: [URL], headers: [String: String]) {
        serializationQueue.sync {
            for url in urls {
                let audioEntry = entryProvider.provideAudioEntry(url: url, headers: headers)
                audioEntry.delegate = self
                entriesQueue.enqueue(item: audioEntry, type: .upcoming)
            }
        }
        checkRenderWaitingAndNotifyIfNeeded()
        sourceQueue.async { [weak self] in
            self?.processSource()
        }
    }

    private func queue(audioEntry: AudioEntry, after afterUrl: URL? = nil) {
        serializationQueue.sync {
            audioEntry.delegate = self
            if let afterUrl = afterUrl {
                if let afterUrlEntry = entriesQueue.items(type: .upcoming).first(where: { $0.id.id == afterUrl.absoluteString }) {
                    entriesQueue.insert(item: audioEntry, type: .upcoming, after: afterUrlEntry)
                } else {
                    // Anchor already left the queue: dropping the
                    // entry silently lost the queued song.
                    entriesQueue.enqueue(item: audioEntry, type: .upcoming)
                }
            } else {
                entriesQueue.enqueue(item: audioEntry, type: .upcoming)
            }
        }
        checkRenderWaitingAndNotifyIfNeeded()
        sourceQueue.async { [weak self] in
            self?.processSource()
        }
    }

    /// Stops the audio playback
    public func stop(clearQueue: Bool = true) {
        guard playerContext.internalState != .stopped else { return }

        serializationQueue.sync {
            stopEngine(reason: .userAction)
        }
        checkRenderWaitingAndNotifyIfNeeded()
        sourceQueue.async { [weak self] in
            guard let self = self else { return }
            self.playerContext.audioReadingEntry?.delegate = nil
            self.playerContext.audioReadingEntry?.close()
            if let playingEntry = self.playerContext.audioPlayingEntry {
                self.processFinishPlaying(entry: playingEntry, with: nil)
            }

            if clearQueue {
                self.clearQueue()
            }
            self.playerContext.entriesLock.lock()
            self.playerContext.audioReadingEntry = nil
            self.playerContext.audioPlayingEntry = nil
            self.playerContext.entriesLock.unlock()

            self.processSource()
        }
    }

    /// Pauses the audio playback
    public func pause() {
        if playerContext.internalState != .paused, playerContext.internalState.contains(.running) {
            stateBeforePaused = playerContext.internalState
            playerContext.setInternalState(to: .paused)
            serializationQueue.sync {
                pauseEngine()
            }
            playerContext.audioPlayingEntry?.suspend()
            sourceQueue.async { [weak self] in
                self?.processSource()
            }
        }
    }

    /// Resumes the audio playback, if previous paused
    public func resume() {
        guard playerContext.internalState == .paused else { return }
        serializationQueue.sync {
            do {
                #if os(iOS) || os(tvOS)
                // A suspended app may have lost its session while paused.
                try AVAudioSession.sharedInstance().setActive(true)
                #endif
                try startEngine()
            } catch {
                // Keep .paused so another resume can retry when hardware is available.
                StreamingLogger.debug("resuming audio engine failed: %@", category: .generic, args: error.localizedDescription)
                return
            }
            playerContext.setInternalState(to: stateBeforePaused)
            if let playingEntry = playerContext.audioReadingEntry {
                if playingEntry.seekRequest.requested {
                    rendererContext.resetBuffers()
                }
                playingEntry.resume()
            }
            startPlayer(resetBuffers: false)
        }
        sourceQueue.async { [weak self] in self?.processSource() }
    }

    /// Seeks the audio to the specified time.
    /// - Parameter time: A `Double` value specifying the time of the requested seek in seconds
    public func seek(to time: Double) {
        // NaN/inf/negative seek times were stored verbatim and
        // reported as progress; non-finite means the start.
        let time = time.isFinite ? max(time, 0) : 0
        guard let playingEntry = playerContext.audioPlayingEntry else {
            return
        }
        playingEntry.seekRequest.lock.lock()
        let alreadyRequestedToSeek = playingEntry.seekRequest.requested
        playingEntry.seekRequest.requested = true
        playingEntry.seekRequest.time = time
        playingEntry.seekRequest.lock.unlock()

        playingEntry.seekRequest.version.write { $0 += 1 }
        if !alreadyRequestedToSeek {
            playingEntry.suspend()
            checkRenderWaitingAndNotifyIfNeeded()
            sourceQueue.async { [weak self] in
                self?.processSource()
            }
        }
    }

    /// Attaches the given `AVAudioNode` to the engine
    /// - Note: The node will be added after the default rate node
    /// - Parameter node: An instance of `AVAudioNode`
    public func attach(node: AVAudioNode) {
        attach(nodes: [node])
    }

    /// Attaches the given `AVAudioNode`s to the engine
    /// - Note: The nodes will be added after the default rate node
    /// - Parameter node: An array of `AVAudioNode` instances
    public func attach(nodes: [AVAudioNode]) {
        let fresh = nodes.filter { !customAttachedNodes.contains($0) }
        customAttachedNodes.append(contentsOf: fresh)
        fresh.forEach(audioEngine.attach)

        reattachCustomNodes()
    }

    /// Detaches the given `AVAudioNode` from the engine
    /// - Parameter node: An instance of `AVAudioNode`
    public func detach(node: AVAudioNode) {
        guard customAttachedNodes.contains(node) else {
            return
        }
        customAttachedNodes.removeAll(where: { $0 == node })
        audioEngine.detach(node)
        reattachCustomNodes()
    }

    /// Detaches the given `AVAudioNode`s from the engine
    /// - Parameter node: An array of `AVAudioNode` instances
    public func detachCustomAttachedNodes() {
        for node in customAttachedNodes {
            audioEngine.detach(node)
        }
        // The array was left populated, so the next reattach
        // reconnected nodes that had been detached.
        customAttachedNodes.removeAll()
        attachAndConnectDefaultNodes()
    }

    // MARK: Private

    /// Setups the audio engine with manual rendering mode.
    private func setupEngine() {
        do {
            // audio engine must be stop before enabling manualRendering mode.
            audioEngine.stop()
            playerRenderProcessor.renderBlock = audioEngine.manualRenderingBlock

            try audioEngine.enableManualRenderingMode(.realtime,
                                                      format: outputAudioFormat,
                                                      maximumFrameCount: maxFramesPerSlice)

            let inputBlock = { [playerRenderProcessor] frameCount -> UnsafePointer<AudioBufferList>? in
                playerRenderProcessor.inRender(inNumberFrames: frameCount)
            }

            let success = audioEngine.inputNode.setManualRenderingInputPCMFormat(outputAudioFormat,
                                                                                 inputBlock: inputBlock)
            guard success else {
                assertionFailure("failure setting manual rendering mode")
                return
            }
            attachAndConnectDefaultNodes()

            audioEngine.prepare()
            try audioEngine.start()
        } catch {
            StreamingLogger.error("⚠️ error setting up audio engine: %@", category: .generic, args: error.localizedDescription)
        }
    }

    /// Creates and configures an `AVAudioUnit` with an output configuration
    /// and assigns it to the `player` variable.
    private func configPlayerNode() {
        AVAudioUnit.createAudioUnit(with: UnitDescriptions.output) { [weak self] result in
            guard let self = self else { return }
            switch result {
            case let .success(unit):
                self.player = unit
                self.playerRenderProcessor.attachCallback(on: unit, audioFormat: self.outputAudioFormat)
            case let .failure(error):
                assertionFailure("couldn't create player unit: \(error)")
                self.raiseUnexpected(error: .audioSystemError(.playerNotFound))
            }
        }
    }

    /// Attaches callbacks to the `playerContext` and `renderProcessor`.
    private func configPlayerContext() {
        playerContext.stateChanged = { [weak self] oldValue, newValue in
            guard let self = self else { return }
            asyncOnMain {
                self.delegate?.audioPlayerStateChanged(player: self, with: newValue, previous: oldValue)
            }
        }

        playerRenderProcessor.audioFinishedPlaying = { [weak self] entry in
            guard let self = self else { return }
            self.serializationQueue.sync {
                let nextEntry = self.entriesQueue.dequeue(type: .buffering)
                self.processFinishPlaying(entry: entry, with: nextEntry)
            }
            self.sourceQueue.async {
                self.processSource()
            }
        }

        fileStreamProcessor.fileStreamCallback = { [weak self] effect in
            guard let self = self else { return }
            switch effect {
            case .processSource:
                self.sourceQueue.async {
                    self.processSource()
                }
            case let .raiseError(error):
                self.raiseUnexpected(error: error)
            }
        }
    }

    /// Attaches and connect nodes to the `AudioEngine`.
    private func attachAndConnectDefaultNodes() {
        audioEngine.attach(rateNode)
        audioEngine.attach(equalizer)
        audioEngine.attach(effectEqualizer)
        audioEngine.attach(delay)
        audioEngine.attach(reverb)
        audioEngine.attach(effectMixer)
        audioEngine.attach(limiter)

        audioEngine.connect(audioEngine.inputNode, to: rateNode, format: nil)
        audioEngine.connect(rateNode, to: equalizer, format: nil)
        audioEngine.connect(equalizer, to: effectEqualizer, format: nil)
        audioEngine.connect(effectEqualizer, to: delay, format: nil)
        audioEngine.connect(delay, to: reverb, format: nil)
        audioEngine.connect(reverb, to: effectMixer, format: nil)
        audioEngine.connect(effectMixer, to: limiter, format: nil)
        audioEngine.connect(limiter, to: audioEngine.mainMixerNode, format: nil)
    }

    private func reattachCustomNodes() {
        audioEngine.connect(audioEngine.inputNode, to: rateNode, format: nil)
        audioEngine.connect(rateNode, to: equalizer, format: nil)
        audioEngine.connect(equalizer, to: effectEqualizer, format: nil)
        audioEngine.connect(effectEqualizer, to: delay, format: nil)
        audioEngine.connect(delay, to: reverb, format: nil)
        audioEngine.connect(reverb, to: effectMixer, format: nil)

        if !customAttachedNodes.isEmpty {
            if let first = customAttachedNodes.first {
                audioEngine.connect(effectMixer, to: first, format: nil)
            }
            for index in 0 ..< customAttachedNodes.count - 1 {
                let current = customAttachedNodes[index]
                let next = customAttachedNodes[index + 1]
                let format = current.inputFormat(forBus: 0)
                audioEngine.connect(current, to: next, format: format)
            }
            if let last = customAttachedNodes.last {
                audioEngine.connect(last, to: limiter, format: nil)
            }
        } else {
            audioEngine.connect(effectMixer, to: limiter, format: nil)
        }
        audioEngine.connect(limiter, to: audioEngine.mainMixerNode, format: nil)
    }

    /// Starts the engine, if not already running.
    ///
    /// - Throws: An `Error` when failed to start the engine.
    private func startEngineIfNeeded() throws {
        guard !isEngineRunning else {
            StreamingLogger.debug("engine already running 🛵", category: .generic)
            return
        }
        try startEngine()
    }

    /// Force starts the engine
    ///
    /// - Throws: An `Error` when failed to start the engine.
    private func startEngine() throws {
        try audioEngine.start()
        StreamingLogger.debug("engine started 🛵", category: .generic)
    }

    /// Pauses the audio engine and stops the player's hardware
    private func pauseEngine() {
        guard isEngineRunning else { return }
        audioEngine.reset()
        audioEngine.pause()
        outputUnit?.stopHardware()
        StreamingLogger.debug("engine paused ⏸", category: .generic)
    }

    /// Stops the audio engine and the player's hardware
    ///
    /// - parameter reason: A value of `AudioPlayerStopReason` indicating the reason the engine stopped.
    private func stopEngine(reason: AudioPlayerStopReason) {
        audioEngine.stop()
        outputUnit?.stopHardware()
        rendererContext.resetBuffers()
        playerContext.setInternalState(to: .stopped)
        playerContext.stopReason.write { $0 = reason }
        StreamingLogger.debug("engine stopped 🛑", category: .generic)
    }

    /// Starts the audio player, resetting the buffers if requested
    ///
    /// - parameter resetBuffers: A `Bool` value indicating if the buffers should be reset, prior starting the player.
    private func startPlayer(resetBuffers: Bool) {
        // `stop()` may have landed while this pass was queued on `sourceQueue`;
        // restarting the hardware then would keep a released player rendering.
        guard playerContext.internalState != .stopped else { return }
        guard let unit = outputUnit else {
            raiseUnexpected(error: .audioSystemError(.playerNotFound))
            return
        }
        if resetBuffers {
            rendererContext.resetBuffers()
        }
        do {
            try startEngineIfNeeded()
            try unit.allocateRenderResources()
            try unit.startHardware()
        } catch {
            stopEngine(reason: .error)
            raiseUnexpected(error: .audioSystemError(.playerStartError))
        }
    }

    /// Processing the `playerContext` state to ensure correct behavior of playing/stop/seek
    private func processSource() {
        dispatchPrecondition(condition: .onQueue(sourceQueue))

        guard playerContext.internalState != .paused else { return }

        if playerContext.internalState == .pendingNext {
            let entry = entriesQueue.dequeue(type: .upcoming)
            playerContext.setInternalState(to: .waitingForData)
            setCurrentReading(entry: entry, startPlaying: true, shouldClearQueue: true)
            rendererContext.resetBuffers()
        } else if let playingEntry = playerContext.audioPlayingEntry,
                  playingEntry.seekRequest.requested,
                  playingEntry != playerContext.audioReadingEntry
        {
            playingEntry.audioStreamState.processedDataFormat = false
            playingEntry.reset()
            if let readingEntry = playerContext.audioReadingEntry {
                readingEntry.delegate = nil
                readingEntry.close()
            }
            if configuration.flushQueueOnSeek {
                playerContext.setInternalState(to: .waitingForDataAfterSeek)
                setCurrentReading(entry: playingEntry, startPlaying: true, shouldClearQueue: true)
            } else {
                entriesQueue.requeueBufferingEntries { audioEntry in
                    audioEntry.reset()
                }
                playerContext.setInternalState(to: .waitingForDataAfterSeek)
                setCurrentReading(entry: playingEntry, startPlaying: true, shouldClearQueue: false)
            }

        } else if playerContext.audioReadingEntry == nil {
            if entriesQueue.count(for: .upcoming) > 0 {
                let entry = entriesQueue.dequeue(type: .upcoming)
                let shouldStartPlaying = playerContext.audioPlayingEntry == nil
                playerContext.setInternalState(to: .waitingForData)
                setCurrentReading(entry: entry, startPlaying: shouldStartPlaying, shouldClearQueue: false)
            } else if playerContext.audioPlayingEntry == nil {
                if playerContext.internalState != .stopped {
                    stopEngine(reason: .eof)
                }
            }
        }

        if let playingEntry = playerContext.audioPlayingEntry,
           playingEntry.audioStreamState.processedDataFormat,
           playingEntry.calculatedBitrate() > 0.0
        {
            let currSeekVersion = playingEntry.seekRequest.version.value
            playingEntry.seekRequest.lock.lock()
            let originalSeekToTimeRequested = playingEntry.seekRequest.requested
            playingEntry.seekRequest.lock.unlock()

            if originalSeekToTimeRequested, playerContext.audioReadingEntry === playingEntry {
                processSeekTime()

                let version = playingEntry.seekRequest.version.value
                if currSeekVersion == version {
                    playingEntry.seekRequest.lock.lock()
                    playingEntry.seekRequest.requested = false
                    playingEntry.seekRequest.lock.unlock()
                }
            }
        }
    }

    private func processSeekTime() {
        assert(playerContext.audioReadingEntry === playerContext.audioPlayingEntry,
               "reading and playing entry must be the same")
        fileStreamProcessor.processSeek()
    }

    private func setCurrentReading(entry: AudioEntry?, startPlaying: Bool, shouldClearQueue: Bool) {
        guard let entry = entry else { return }
        StreamingLogger.debug("Setting current reading entry to: %@", category: .generic, args: entry.debugDescription)
        if startPlaying {
            rendererContext.fillSilenceAudioBuffer()
        }

        fileStreamProcessor.closeFileStreamIfNeeded()

        if let readingEntry = playerContext.audioReadingEntry {
            readingEntry.delegate = nil
            readingEntry.close()
        }

        entry.delegate = self
        entry.seek(at: 0)
        playerContext.entriesLock.lock()
        playerContext.audioReadingEntry = entry
        playerContext.entriesLock.unlock()

        if startPlaying {
            if shouldClearQueue {
                clearQueue()
            }
            processFinishPlaying(entry: playerContext.audioPlayingEntry, with: entry)
            startPlayer(resetBuffers: true)
        } else {
            entriesQueue.enqueue(item: entry, type: .buffering)
        }
    }

    private func processFinishPlaying(entry: AudioEntry?, with nextEntry: AudioEntry?) {
        let playingEntry = playerContext.entriesLock.withLock { playerContext.audioPlayingEntry }
        guard entry == playingEntry else { return }

        let isPlayingSameItemProbablySeek = playerContext.audioPlayingEntry === nextEntry

        if let nextEntry = nextEntry {
            if !isPlayingSameItemProbablySeek {
                nextEntry.lock.withLock {
                    nextEntry.seekTime = 0
                }
                nextEntry.seekRequest.lock.withLock {
                    nextEntry.seekRequest.requested = false
                }
            }
            playerContext.entriesLock.lock()
            playerContext.audioPlayingEntry = nextEntry
            let playingQueueEntryId = playerContext.audioPlayingEntry?.id ?? AudioEntryId(id: "")
            playerContext.entriesLock.unlock()

            if let entry = entry, !isPlayingSameItemProbablySeek {
                let entryId = entry.id
                let progressInFrames = entry.progressInFrames()
                let progress = Double(progressInFrames) / outputAudioFormat.basicStreamDescription.mSampleRate
                let duration = entry.duration()
                asyncOnMain { [weak self] in
                    guard let self else { return }
                    self.delegate?.audioPlayerDidFinishPlaying(
                        player: self,
                        entryId: entryId,
                        stopReason: self.stopReason,
                        progress: progress,
                        duration: duration
                    )
                }
            }
            if !isPlayingSameItemProbablySeek {
                playerContext.setInternalState(to: .waitingForData)

                asyncOnMain { [weak self] in
                    guard let self = self else { return }
                    self.delegate?.audioPlayerDidStartPlaying(player: self, with: playingQueueEntryId)
                }
            }
        } else {
            playerContext.entriesLock.lock()
            playerContext.audioPlayingEntry = nil
            playerContext.entriesLock.unlock()
            if let entry = entry, !isPlayingSameItemProbablySeek {
                let entryId = entry.id
                let progressInFrames = entry.progressInFrames()
                let progress = Double(progressInFrames) / outputAudioFormat.basicStreamDescription.mSampleRate
                let duration = entry.duration()

                sourceQueue.async { [weak self] in
                    guard let self else { return }
                    self.processSource()
                    asyncOnMain {
                        self.delegate?.audioPlayerDidFinishPlaying(
                            player: self,
                            entryId: entryId,
                            stopReason: self.stopReason,
                            progress: progress,
                            duration: duration
                        )
                    }
                }
            }
        }
        sourceQueue.async { [weak self] in
            self?.processSource()
        }
        checkRenderWaitingAndNotifyIfNeeded()
    }

    /// Clears pending queues and informs the delegate
    private func clearQueue() {
        let pendingItems = entriesQueue.pendingEntriesId()
        entriesQueue.removeAll()
        if !pendingItems.isEmpty {
            asyncOnMain { [weak self] in
                guard let self = self else { return }
                self.delegate?.audioPlayerDidCancel(player: self, queuedItems: pendingItems)
            }
        }
    }

    /// Signals the packet process
    private func checkRenderWaitingAndNotifyIfNeeded() {
        if rendererContext.waiting.value {
            rendererContext.packetsSemaphore.signal()
        }
    }

    private func raiseUnexpected(error: AudioPlayerError) {
        playerContext.setInternalState(to: .error)
        asyncOnMain { [weak self] in
            guard let self = self else { return }
            self.delegate?.audioPlayerUnexpectedError(player: self, error: error)
        }
        StreamingLogger.error("Error: %@", category: .generic, args: error.localizedDescription)
    }
}

extension AudioPlayer: AudioStreamSourceDelegate {
    public func dataAvailable(source: CoreAudioStreamSource, data: Data) {
        guard let readingEntry = playerContext.audioReadingEntry, readingEntry.has(same: source) else {
            return
        }

        if !fileStreamProcessor.isFileStreamOpen {
            let openFileStreamStatus = fileStreamProcessor.openFileStream(with: source.audioFileHint)
            guard openFileStreamStatus == noErr else {
                let streamError = AudioFileStreamError(status: openFileStreamStatus)
                raiseUnexpected(error: .audioSystemError(.fileStreamError(streamError)))
                return
            }
        }

        readingEntry.noteStreamBytes(data)
        if fileStreamProcessor.isFileStreamOpen {
            let streamBytesStatus = fileStreamProcessor.parseFileStreamBytes(data: data)
            guard streamBytesStatus == noErr else {
                if let playingEntry = playerContext.audioPlayingEntry, playingEntry.has(same: source) {
                    let streamBytesError = AudioFileStreamError(status: streamBytesStatus)
                    raiseUnexpected(error: .streamParseBytesFailure(streamBytesError))
                } else {
                    // A buffering (next) entry that fails to parse
                    // was left as the reading entry forever, so no
                    // later entry ever started buffering.
                    readingEntry.delegate = nil
                    readingEntry.close()
                    playerContext.entriesLock.lock()
                    if playerContext.audioReadingEntry === readingEntry {
                        playerContext.audioReadingEntry = nil
                    }
                    playerContext.entriesLock.unlock()
                    sourceQueue.async { [weak self] in self?.processSource() }
                }
                return
            }

            if playerContext.audioReadingEntry == nil {
                source.close()
            }
        }
    }

    public func errorOccurred(source: CoreAudioStreamSource, error: Error) {
        guard let entry = playerContext.audioReadingEntry, entry.has(same: source) else { return }
        raiseUnexpected(error: .networkError(.failure(error)))
    }

    public func endOfFileOccurred(source: CoreAudioStreamSource) {
        let hasSameSource = playerContext.audioReadingEntry?.has(same: source) ?? false
        guard playerContext.audioReadingEntry == nil || hasSameSource else {
            source.delegate = nil
            source.close()
            return
        }
        let queuedItemId = playerContext.audioReadingEntry?.id
        asyncOnMain { [weak self] in
            guard let self = self else { return }
            guard let itemId = queuedItemId else { return }
            self.delegate?.audioPlayerDidFinishBuffering(player: self, with: itemId)
        }

        guard let readingEntry = playerContext.audioReadingEntry else {
            source.delegate = nil
            source.close()
            return
        }

        if let stream = fileStreamProcessor.audioFileStream {
            _ = AudioFileStreamParseBytes(stream, 0, nil, [])
        }
        readingEntry.lock.lock()
        readingEntry.framesState.lastFrameQueued = readingEntry.framesState.queued
        readingEntry.lock.unlock()

        readingEntry.delegate = nil
        readingEntry.close()

        playerContext.entriesLock.lock()
        playerContext.audioReadingEntry = nil
        playerContext.entriesLock.unlock()

        sourceQueue.async { [weak self] in
            guard let self = self else { return }
            self.processSource()
        }
    }

    public func metadataReceived(data: [String: String]) {
        asyncOnMain { [weak self] in
            guard let self = self else { return }
            self.delegate?.audioPlayerDidReadMetadata(player: self, metadata: data)
        }
    }
}

private extension SoundEffectReverb {
    var avPreset: AVAudioUnitReverbPreset {
        switch self {
        case .none, .mediumHall: return .mediumHall
        case .smallRoom: return .smallRoom
        case .mediumRoom: return .mediumRoom
        case .largeRoom: return .largeRoom
        case .largeHall: return .largeHall
        case .largeHall2: return .largeHall2
        case .cathedral: return .cathedral
        case .plate: return .plate
        }
    }
}
#endif
