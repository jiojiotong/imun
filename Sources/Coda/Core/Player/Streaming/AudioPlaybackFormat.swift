// SPDX-License-Identifier: GPL-3.0-only
// Adapted from MeloX a41ea0e1 (GPL-3.0-only). See ThirdPartyNotices/MeloX.md.
#if os(iOS) || CODA_STREAMING_TESTS
@preconcurrency import AVFoundation
import Foundation

enum AudioPlaybackFormat {
    /// Remote metadata load cap. The deck awaits this before it
    /// even creates the player, and AVURLAsset track loading on a
    /// hung CDN has no deadline of its own: playback sat in
    /// "loading" forever with no failure callback. Past the cap
    /// the format is nil and the deck falls back to its default
    /// output format, exactly as for an unreadable asset. (The
    /// duration probe in PlayerServiceIOS caps the same way.)
    static let remoteLoadTimeout: Duration = .seconds(2)

    private struct RemoteFormat: Sendable {
        let sampleRate: Double
        let channelCount: AVAudioChannelCount
        let layoutTag: AudioChannelLayoutTag?
    }

    static func load(from url: URL) async -> AVAudioFormat? {
        // The deck calls this on the main actor before creating the
        // player; opening the file there was synchronous IO on the
        // start path.
        let loaded = url.isFileURL
            ? await Task.detached(priority: .userInitiated) {
                loadLocalFormat(from: url)
            }.value
            : await loadRemoteFormat(from: url)
        guard let remote = loaded,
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

    private static func loadRemoteFormat(from url: URL) async -> RemoteFormat? {
        // Not a task group: its scope waits for every child, so a
        // hung AVURLAsset load that ignores cancellation held the
        // deck past the cap the timeout was meant to enforce.
        await withCheckedContinuation { continuation in
            let gate = ResumeOnce(continuation)
            Task {
                let asset = AVURLAsset(url: url)
                guard let track = try? await asset.loadTracks(withMediaType: .audio).first,
                      let description = try? await track.load(.formatDescriptions).first else {
                    gate.resume(nil); return
                }
                let format = AVAudioFormat(cmAudioFormatDescription: description)
                gate.resume(RemoteFormat(
                    sampleRate: format.sampleRate,
                    channelCount: format.channelCount,
                    layoutTag: format.channelLayout?.layoutTag))
            }
            Task {
                try? await Task.sleep(for: remoteLoadTimeout)
                gate.resume(nil)
            }
        }
    }

    private final class ResumeOnce: @unchecked Sendable {
        private let lock = NSLock()
        private var continuation: CheckedContinuation<RemoteFormat?, Never>?
        init(_ continuation: CheckedContinuation<RemoteFormat?, Never>) {
            self.continuation = continuation
        }
        func resume(_ value: RemoteFormat?) {
            lock.lock()
            let pending = continuation
            continuation = nil
            lock.unlock()
            pending?.resume(returning: value)
        }
    }
}

#endif
