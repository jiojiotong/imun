import AVFoundation
import Foundation
import Testing
@testable import CodaCore

@Suite("Audio spectrum tests")
@MainActor
struct AudioSpectrumTests {
    private func sineBuffer() throws -> AVAudioPCMBuffer {
        let format = try #require(AVAudioFormat(standardFormatWithSampleRate: 44_100, channels: 2))
        let buffer = try #require(AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 4096))
        buffer.frameLength = 4096
        let channels = try #require(buffer.floatChannelData)
        for frame in 0..<4096 {
            let value = Float(sin(2 * Double.pi * 440 * Double(frame) / 44_100)) * 0.5
            channels[0][frame] = value
            channels[1][frame] = value
        }
        return buffer
    }

    private func feed(_ buffer: AVAudioPCMBuffer) {
        #if os(macOS)
        AudioSpectrum.shared.ingest(buffer)
        #else
        AudioSpectrum.shared.makeStreamingSink()(buffer)
        #endif
    }

    @Test func liveExpiresAndResetClearsLevels() async throws {
        let spectrum = AudioSpectrum.shared
        spectrum.reset()
        #expect(!spectrum.isLive)
        feed(try sineBuffer())
        #expect(spectrum.isLive)
        // Liveness is a timestamp, not a latch: with no further
        // buffers (pause/stop) it must expire by itself.
        try await Task.sleep(nanoseconds: 1_100_000_000)
        #expect(!spectrum.isLive)
        feed(try sineBuffer())
        #expect(spectrum.isLive)
        spectrum.reset()
        #expect(!spectrum.isLive)
        for band in 0..<AudioSpectrum.bandCount {
            #expect(spectrum.level(at: band) == 0)
        }
    }
}
