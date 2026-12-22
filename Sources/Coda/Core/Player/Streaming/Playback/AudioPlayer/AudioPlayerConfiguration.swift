#if os(iOS) || os(tvOS) || CODA_STREAMING_TESTS
//
//  Created by Dimitrios Chatzieleftheriou on 09/07/2020.
//  Copyright © 2020 Decimal. All rights reserved.
//

import Foundation

public struct AudioPlayerConfiguration: Equatable {
    /// All pending items will be flushed when seeking a track if this is set to `true`
    let flushQueueOnSeek: Bool
    /// The size of the decompressed buffer.
    let bufferSizeInSeconds: Double
    /// Number of seconds of audio required to before playback first starts.
    /// - note: Must be larger that `bufferSizeInSeconds`
    let secondsRequiredToStartPlaying: Double
    /// Number of seconds of audio required after seek occurs.
    let gracePeriodAfterSeekInSeconds: Double
    /// Number of seconds of audio required to before playback resumes after a buffer underrun
    /// - note: Must be larger that `bufferSizeInSeconds`
    let secondsRequiredToStartPlayingAfterBufferUnderrun: Int

    /// Enables the internal logs
    let enableLogs: Bool

    public static let `default` = AudioPlayerConfiguration(flushQueueOnSeek: false,
                                                           bufferSizeInSeconds: 10,
                                                           secondsRequiredToStartPlaying: 1,
                                                           gracePeriodAfterSeekInSeconds: 0.5,
                                                           secondsRequiredToStartPlayingAfterBufferUnderrun: 7,
                                                           enableLogs: false)
    /// Initializes the configuration for the `AudioPlayer`
    ///
    /// Parameters are pre set for convenience
    ///
    /// - parameter flushQueueOnSeek: All pending items will be flushed when seeking a track if this is set to `true`
    /// - parameter bufferSizeInSeconds: The size of the decompressed buffer.
    /// - parameter secondsRequiredToStartPlaying: Number of seconds of audio required to before playback first starts.
    /// - parameter gracePeriodAfterSeekInSeconds: Number of seconds of audio required after seek occurs.
    /// - parameter secondsRequiredToStartPlayingAfterBufferUnderrun: Number of seconds of audio required to before playback resumes after a buffer underrun
    /// - parameter enableLogs: Enables the internal logs
    ///
    public init(flushQueueOnSeek: Bool = true,
                bufferSizeInSeconds: Double = 10,
                secondsRequiredToStartPlaying: Double = 1,
                gracePeriodAfterSeekInSeconds: Double = 0.5,
                secondsRequiredToStartPlayingAfterBufferUnderrun: Int = 1,
                enableLogs: Bool = false)
    {
        self.flushQueueOnSeek = flushQueueOnSeek
        self.bufferSizeInSeconds = bufferSizeInSeconds
        self.secondsRequiredToStartPlaying = secondsRequiredToStartPlaying
        self.gracePeriodAfterSeekInSeconds = gracePeriodAfterSeekInSeconds
        self.secondsRequiredToStartPlayingAfterBufferUnderrun = secondsRequiredToStartPlayingAfterBufferUnderrun
        self.enableLogs = enableLogs
    }

    /// Normalize values on any zero values passed
    func normalizeValues() -> AudioPlayerConfiguration {
        let defaults = AudioPlayerConfiguration.default
        // Only zero was normalized: NaN/negative/huge values
        // reached buffer sizing and comparisons verbatim.
        func sane(_ value: Double, _ fallback: Double, _ cap: Double) -> Double {
            value.isFinite && value > 0 ? min(value, cap) : fallback
        }
        let bufferSizeInSeconds = sane(self.bufferSizeInSeconds,
                                       defaults.bufferSizeInSeconds, 120)
        let secondsRequiredToStartPlaying = min(
            sane(self.secondsRequiredToStartPlaying,
                 defaults.secondsRequiredToStartPlaying, 120),
            bufferSizeInSeconds)
        let gracePeriodAfterSeekInSeconds = self.gracePeriodAfterSeekInSeconds == 0
            ? 0
            : sane(self.gracePeriodAfterSeekInSeconds,
                   defaults.gracePeriodAfterSeekInSeconds, 30)
        let secondsRequiredToStartPlayingAfterBufferUnderrun =
            self.secondsRequiredToStartPlayingAfterBufferUnderrun > 0
            ? min(self.secondsRequiredToStartPlayingAfterBufferUnderrun, 120)
            : defaults.secondsRequiredToStartPlayingAfterBufferUnderrun

        return AudioPlayerConfiguration(flushQueueOnSeek: flushQueueOnSeek,
                                        bufferSizeInSeconds: bufferSizeInSeconds,
                                        secondsRequiredToStartPlaying: secondsRequiredToStartPlaying,
                                        gracePeriodAfterSeekInSeconds: gracePeriodAfterSeekInSeconds,
                                        secondsRequiredToStartPlayingAfterBufferUnderrun: secondsRequiredToStartPlayingAfterBufferUnderrun,
                                        enableLogs: enableLogs)
    }
}
#endif
