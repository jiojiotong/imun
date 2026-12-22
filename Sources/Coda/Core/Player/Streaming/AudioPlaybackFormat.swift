// SPDX-License-Identifier: GPL-3.0-only
// Adapted from MeloX a41ea0e1 (GPL-3.0-only). See ThirdPartyNotices/MeloX.md.
#if os(iOS) || os(tvOS) || CODA_STREAMING_TESTS
@preconcurrency import AVFoundation
import Foundation

enum AudioPlaybackFormat {
    /// Metadata probe cap. The player awaits this before it even
    /// creates the streaming player, and AVURLAsset loading on a
    /// hung CDN has no deadline of its own: playback sat in
    /// "loading" forever with no failure callback. Past the cap
    /// the format is nil (the deck falls back to its default
    /// output format, exactly as for an unreadable asset) and the
    /// duration is unmeasured (the asset plays anyway). One cap
    /// bounds both answers: the duration probe and the format
    /// probe used to run serially on separate assets, stacking
    /// 1.5s + 2s of dead time -- and two metadata fetches -- in
    /// front of every tap-to-play on a slow CDN.
    static let remoteLoadTimeout: Duration = .milliseconds(1500)

    /// Format + measured duration from one asset load.
    struct Probe {
        let format: AVAudioFormat?
        /// -1 when unmeasured (not asked, unreadable, or past cap).
        let durationSeconds: Double
    }

    private struct RemoteFormat: Sendable {
        let sampleRate: Double
        let channelCount: AVAudioChannelCount
        let layoutTag: AudioChannelLayoutTag?
    }

    static func load(from url: URL) async -> AVAudioFormat? {
        await probe(from: url, needsDuration: false).format
    }

    /// One AVURLAsset answers both questions the start path asks
    /// -- output format for the deck, measured duration for the
    /// spoken-notice check -- with the two loads in flight
    /// together under the single cap above.
    static func probe(from url: URL, needsDuration: Bool) async -> Probe {
        // Not a task group: its scope waits for every child, so a
        // hung AVURLAsset load that ignores cancellation held the
        // deck past the cap the timeout was meant to enforce.
        let raw: (RemoteFormat?, Double) =
            await withCheckedContinuation { continuation in
                let gate = ResumeOnce(continuation)
                Task {
                    if url.isFileURL {
                        // Opening the file on the caller's actor was
                        // synchronous IO on the start path.
                        async let format = Task.detached(
                            priority: .userInitiated) {
                            loadLocalFormat(from: url)
                        }.value
                        async let duration = durationSeconds(
                            of: AVURLAsset(url: url), needed: needsDuration)
                        gate.resume((await format, await duration))
                    } else {
                        let asset = AVURLAsset(url: url)
                        async let duration = durationSeconds(
                            of: asset, needed: needsDuration)
                        let format = await remoteFormat(of: asset)
                        gate.resume((format, await duration))
                    }
                }
                Task {
                    try? await Task.sleep(for: remoteLoadTimeout)
                    gate.resume((nil, -1))
                }
            }
        return Probe(format: audioFormat(raw.0), durationSeconds: raw.1)
    }

    private static func durationSeconds(of asset: AVURLAsset,
                                        needed: Bool) async -> Double {
        guard needed,
              let duration = try? await asset.load(.duration) else { return -1 }
        let seconds = duration.seconds
        return seconds.isFinite && seconds >= 0 ? seconds : -1
    }

    private static func audioFormat(_ remote: RemoteFormat?) -> AVAudioFormat? {
        guard let remote,
              remote.sampleRate.isFinite, remote.sampleRate > 0,
              remote.channelCount > 0 else { return nil }
        if let layoutTag = remote.layoutTag,
           let layout = AVAudioChannelLayout(layoutTag: layoutTag) {
            return AVAudioFormat(
                commonFormat: .pcmFormatFloat32,
                sampleRate: remote.sampleRate,
                interleaved: true,
                channelLayout: layout
            )
        }
        return AVAudioFormat(
            commonFormat: .pcmFormatFloat32,
            sampleRate: remote.sampleRate,
            channels: remote.channelCount,
            interleaved: true
        )
    }

    private static func loadLocalFormat(from url: URL) -> RemoteFormat? {
        guard let file = try? AVAudioFile(forReading: url) else { return nil }
        let format = file.processingFormat
        return RemoteFormat(
            sampleRate: format.sampleRate,
            channelCount: format.channelCount,
            layoutTag: format.channelLayout?.layoutTag
        )
    }

    private static func remoteFormat(of asset: AVURLAsset) async -> RemoteFormat? {
        guard let track = try? await asset.loadTracks(withMediaType: .audio).first,
              let description = try? await track.load(.formatDescriptions).first else {
            return nil
        }
        let format = AVAudioFormat(cmAudioFormatDescription: description)
        return RemoteFormat(
            sampleRate: format.sampleRate,
            channelCount: format.channelCount,
            layoutTag: format.channelLayout?.layoutTag)
    }

    private final class ResumeOnce<Value>: @unchecked Sendable {
        private let lock = NSLock()
        private var continuation: CheckedContinuation<Value, Never>?
        init(_ continuation: CheckedContinuation<Value, Never>) {
            self.continuation = continuation
        }
        func resume(_ value: Value) {
            lock.lock()
            let pending = continuation
            continuation = nil
            lock.unlock()
            pending?.resume(returning: value)
        }
    }
}

#endif
