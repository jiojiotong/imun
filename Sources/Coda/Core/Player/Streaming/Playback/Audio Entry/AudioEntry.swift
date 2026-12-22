#if os(iOS) || os(tvOS) || CODA_STREAMING_TESTS
//
//  Created by Dimitrios Chatzieleftheriou on 27/05/2020.
//  Copyright © 2020 Decimal. All rights reserved.
//

import AudioToolbox
import AVFoundation

public struct AudioEntryId: Equatable {
    var unique = UUID()
    public var id: String
}

class AudioEntry {
    private let estimationMinPackets = 2
    private let estimationMinPacketsPreferred = 64

    let lock = UnfairLock()

    weak var delegate: AudioStreamSourceDelegate?

    let id: AudioEntryId

    /// The sample rate from the `audioStreamFormat`
    var sampleRate: Float

    var audioFileHint: AudioFileTypeID {
        source.audioFileHint
    }

    var length: Int {
        source.length
    }

    var progress: Double {
        lock.lock(); defer { lock.unlock() }
        let rate = outputAudioFormat.sampleRate
        guard rate.isFinite, rate > 0, seekTime.isFinite else { return 0 }
        let value = seekTime + Double(framesState.played) / rate
        return value.isFinite ? max(value, 0) : 0
    }

    var framesPlayed: Int {
        lock.lock(); defer { lock.unlock() }
        return framesState.played
    }

    var audioStreamFormat = AudioStreamBasicDescription()

    /// Hold the seek time, if a seek was requested
    var seekTime: Double

    private(set) var seekRequest: SeekRequest
    private(set) var audioStreamState: AudioStreamState
    private(set) var framesState: EntryFramesState
    private(set) var processedPacketsState: ProcessedPacketsState

    var packetDuration: Double

    private var averagePacketByteSize: Double {
        let packets = processedPacketsState
        guard !packets.isEmpty else { return 0 }
        return Double(packets.sizeTotal) / Double(packets.count)
    }

    private let source: CoreAudioStreamSource
    private let outputAudioFormat: AVAudioFormat

    init(source: CoreAudioStreamSource, entryId: AudioEntryId, outputAudioFormat: AVAudioFormat) {
        self.source = source
        self.outputAudioFormat = outputAudioFormat
        id = entryId

        seekTime = 0.0
        seekRequest = SeekRequest()
        processedPacketsState = ProcessedPacketsState()
        framesState = EntryFramesState()
        audioStreamState = AudioStreamState()
        sampleRate = 0
        packetDuration = 0
    }

    func close() {
        source.delegate = nil
        source.close()
    }

    func suspend() {
        source.suspend()
    }

    func resume() {
        source.resume()
    }

    func seek(at offset: Int) {
        lock.withLock {
            // The table is read only from bytes that arrive in order from byte 0.
            if seekTableCollector.isCollecting {
                if offset == 0 { seekTableCollector = FLACSeekTableCollector() } else { seekTableCollector.abandon() }
            }
        }
        source.delegate = self
        source.seek(at: offset)
    }

    /// The FLAC seek table read from the start of this entry's stream.
    private var seekTableCollector = FLACSeekTableCollector()

    var flacSeekTable: FLACSeekTable? {
        lock.withLock { seekTableCollector.table }
    }

    /// Bytes just delivered by the source, in order.
    func noteStreamBytes(_ data: Data) {
        guard audioFileHint == kAudioFileFLACType else { return }
        lock.withLock {
            if seekTableCollector.isCollecting { seekTableCollector.append(data) }
        }
    }

    func reset() {
        lock.lock(); defer { lock.unlock() }
        framesState.played = 0
        framesState.queued = 0
        framesState.lastFrameQueued = -1
    }

    func has(same source: CoreAudioStreamSource) -> Bool {
        source === self.source
    }

    func calculatedBitrate() -> Double {
        lock.lock(); defer { lock.unlock() }
        let packets = processedPacketsState
        if packetDuration.isFinite, packetDuration > 0 {
            let packetsCount = packets.count
            if packetsCount > estimationMinPacketsPreferred ||
                (audioStreamFormat.mBytesPerFrame == 0 && packetsCount > estimationMinPackets)
            {
                return averagePacketByteSize / packetDuration * 8
            }
        }
        let fallback = Double(audioStreamFormat.mBytesPerFrame)
            * audioStreamFormat.mSampleRate * 8
        return fallback.isFinite && fallback > 0 ? fallback : 0
    }

    func progressInFrames() -> Float {
        lock.lock(); defer { lock.unlock() }
        guard seekTime.isFinite, audioStreamFormat.mSampleRate.isFinite,
              audioStreamFormat.mSampleRate > 0 else {
            return Float(max(framesState.played, 0))
        }
        let frames = seekTime * audioStreamFormat.mSampleRate
            + Double(framesState.played)
        return frames.isFinite ? Float(max(frames, 0)) : 0
    }

    func duration(allowEstimate: Bool = true) -> Double {
        lock.lock()
        // sampleRate and the format's rate are separate fields; a
        // zero/NaN format rate divided into inf/NaN durations.
        guard sampleRate > 0, audioStreamFormat.mSampleRate.isFinite,
              audioStreamFormat.mSampleRate > 0 else {
            lock.unlock()
            return 0
        }

        if let table = audioStreamState.packetTableInfo, table.mNumberValidFrames > 0 {
            let duration = Double(table.mNumberValidFrames) / audioStreamFormat.mSampleRate
            lock.unlock()
            return duration
        }
        if let audioDataPacketOffset = audioStreamState.dataPacketOffset {
            let framesPerPacket = UInt64(audioStreamFormat.mFramesPerPacket)
            if audioDataPacketOffset > 0, framesPerPacket > 0 {
                let (frames, overflow) = audioDataPacketOffset
                    .multipliedReportingOverflow(by: framesPerPacket)
                guard !overflow else { lock.unlock(); return 0 }
                let duration = Double(frames) / audioStreamFormat.mSampleRate
                lock.unlock()
                return duration
            }
        }
        lock.unlock()
        guard allowEstimate else { return 0 }
        let calculatedBitrate = self.calculatedBitrate()
        if !calculatedBitrate.isFinite || calculatedBitrate < 1.0 || source.length <= 0 {
            return 0
        }
        let estimate = Double(audioDataLengthBytes()) / (calculatedBitrate / 8)
        return estimate.isFinite && estimate > 0 ? estimate : 0
    }

    func audioDataLengthBytes() -> UInt {
        if let byteCount = audioStreamState.dataByteCount {
            return byteCount > 0 ? UInt(byteCount) : 0
        }
        // Negative/oversized offsets trapped the UInt conversions
        // and subtraction.
        guard source.length > 0,
              audioStreamState.dataOffset < UInt64(source.length) else { return 0 }
        return UInt(UInt64(source.length) - audioStreamState.dataOffset)
    }
}

extension AudioEntry: AudioStreamSourceDelegate {
    func dataAvailable(source: CoreAudioStreamSource, data: Data) {
        delegate?.dataAvailable(source: source, data: data)
    }

    func errorOccurred(source: CoreAudioStreamSource, error: Error) {
        delegate?.errorOccurred(source: source, error: error)
    }

    func endOfFileOccurred(source: CoreAudioStreamSource) {
        delegate?.endOfFileOccurred(source: source)
    }

    func metadataReceived(data: [String: String]) {
        delegate?.metadataReceived(data: data)
    }
}

extension AudioEntry: Equatable {
    public static func == (lhs: AudioEntry, rhs: AudioEntry) -> Bool {
        lhs.id == rhs.id
    }
}

extension AudioEntry: CustomDebugStringConvertible {
    public var debugDescription: String {
        "[AudioEntry: \(id)]"
    }
}
#endif
