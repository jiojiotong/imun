import Foundation
import XCTest
@testable import DeckHarness

/// Dig 201-250 streaming-player edges.
final class Dig201250StreamingTests: XCTestCase {

    // 221/222: co64 fourcc, atom-size guards, offset patching
    func testMp4Co64AndGuards() throws {
        XCTAssertEqual(Atoms.co64, Atoms.fourCcToInt("co64"))
        let restructure = Mp4Restructure()
        // atomSize 0 used to spin checkIsOptimized forever.
        var zero = Data([0, 0, 0, 0])
        zero.append(Data("free".utf8))
        XCTAssertThrowsError(try restructure.checkIsOptimized(data: zero))
        XCTAssertEqual(restructure.seekAdjusted(offset: 10), 10)
    }

    func testMp4StcoPatchRoundTrip() throws {
        // ftyp(16) + moov containing one stco entry pointing at 100.
        func atom(_ type: String, _ payload: Data) -> Data {
            var data = Data()
            var size = UInt32(payload.count + 8).bigEndian
            withUnsafeBytes(of: &size) { data.append(contentsOf: $0) }
            data.append(Data(type.utf8))
            data.append(payload)
            return data
        }
        var stcoPayload = Data([0, 0, 0, 0, 0, 0, 0, 1]) // version/flags + count
        var entry = UInt32(100).bigEndian
        withUnsafeBytes(of: &entry) { stcoPayload.append(contentsOf: $0) }
        let moov = atom("moov", atom("stco", stcoPayload))
        let file = atom("ftyp", Data(repeating: 0, count: 8))
            + atom("mdat", Data()) + moov
        let restructure = Mp4Restructure()
        let info = try restructure.checkIsOptimized(data: file)
        XCTAssertEqual(info?.moovOffset, 24)
        let (initial, _) = try restructure.restructureMoov(data: file)
        // Entry must be 100 + moov size, big-endian.
        let expected = UInt32(100 + moov.count)
        let bytes = [UInt8](initial.suffix(4))
        XCTAssertEqual(bytes, [UInt8(expected >> 24), UInt8(expected >> 16),
                               UInt8(expected >> 8), UInt8(expected)])
    }

    // 223/224/229: ByteBuffer bounds/endian, Queue clamp, BufferContext
    func testByteBufferEdges() throws {
        var buffer = ByteBuffer(size: 10)
        buffer.offset = 8
        buffer.writeBytes(Data(repeating: 7, count: 15))
        XCTAssertEqual(buffer.length, 23)
        XCTAssertEqual(buffer.offset, 23)

        var roundTrip = ByteBuffer(size: 0)
        roundTrip.put(UInt32(0x0102_0304))
        roundTrip.rewind()
        let value: UInt32 = try roundTrip.getInteger()
        XCTAssertEqual(value, 0x0102_0304)

        var negative = ByteBuffer(data: Data([1, 2, 3]))
        XCTAssertThrowsError(try negative.readBytes(-1))
        XCTAssertThrowsError(try negative.getInteger(-1) as UInt32)
        negative.length = -5
        XCTAssertEqual(negative.length, 0)

        let queue = Queue<Int>()
        queue.enqueue(item: 1)
        queue.insert(item: 2, at: 99)
        queue.insert(item: 3, at: -99)
        XCTAssertEqual(queue.count, 3)

        let context = BufferContext(sizeInBytes: 0, totalFrameCount: 0)
        XCTAssertEqual(context.end, 0)
    }

    // 226/230/231: configuration normalization, deck validation
    @MainActor func testDeckAndConfigEdges() {
        let config = AudioPlayerConfiguration(
            bufferSizeInSeconds: .nan,
            secondsRequiredToStartPlaying: -5,
            gracePeriodAfterSeekInSeconds: .infinity,
            secondsRequiredToStartPlayingAfterBufferUnderrun: -3
        ).normalizeValues()
        XCTAssertTrue(config.bufferSizeInSeconds.isFinite)
        XCTAssertGreaterThan(config.bufferSizeInSeconds, 0)
        XCTAssertGreaterThan(config.secondsRequiredToStartPlaying, 0)
        XCTAssertTrue(config.gracePeriodAfterSeekInSeconds.isFinite)
        XCTAssertGreaterThan(config.secondsRequiredToStartPlayingAfterBufferUnderrun, 0)

        XCTAssertNil(AudioPlaybackDeck.validatedDuration(
            1e308, referenceDuration: 0))
        let deck = AudioPlaybackDeck()
        deck.rate = -1
        XCTAssertEqual(deck.rate, 0)
        deck.rate = .nan
        XCTAssertEqual(deck.rate, 0)
    }
}
