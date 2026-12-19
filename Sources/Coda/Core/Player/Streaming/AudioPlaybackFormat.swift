// SPDX-License-Identifier: GPL-3.0-only
// Adapted from MeloX a41ea0e1 (GPL-3.0-only). See ThirdPartyNotices/MeloX.md.
#if os(iOS) || CODA_STREAMING_TESTS
@preconcurrency import AVFoundation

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
        guard let remote = loaded else { return nil }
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
        await withTaskGroup(of: RemoteFormat?.self) { group in
            group.addTask {
                let asset = AVURLAsset(url: url)
                guard let track = try? await asset.loadTracks(withMediaType: .audio).first,
                      let description = try? await track.load(.formatDescriptions).first else { return nil }
                let format = AVAudioFormat(cmAudioFormatDescription: description)
                return RemoteFormat(
                    sampleRate: format.sampleRate,
                    channelCount: format.channelCount,
                    layoutTag: format.channelLayout?.layoutTag
                )
            }
            group.addTask {
                try? await Task.sleep(for: remoteLoadTimeout)
                return nil
            }
            defer { group.cancelAll() }
            return await group.next() ?? nil
        }
    }
}

#endif
