import Foundation
import Testing
@testable import CodaCore

@Suite("Playback log reporting")
struct PlaybackLogReporterTests {
    private func attempt(_ name: String, id: Int? = nil, platform: String = "wy",
                         quality: String = "flac", reason: String = "") -> PlaybackLogReporter.Attempt {
        .init(sourceName: name, sourceManagedID: id, platform: platform,
              quality: quality, reason: reason)
    }

    @Test func winnerAndOtherSourcesCollapseToOneEntryEach() {
        let entries = PlaybackLogReporter.entries(
            title: "晴天", artist: "周杰伦",
            winner: attempt("fish_music", id: 3),
            failures: [
                attempt("fish_music", id: 3, quality: "flac24bit", reason: "HTTP 410"),
                attempt("非常刀", id: 5, reason: "HTTP 410"),
                attempt("非常刀", id: 5, platform: "tx", quality: "320k", reason: "超时"),
            ])
        #expect(entries.count == 2)
        #expect(entries[0].result == .success)
        #expect(entries[0].sourceName == "fish_music")
        #expect(entries[0].sourceManagedID == 3)
        #expect(entries[0].reason.isEmpty)
        #expect(entries[1].result == .fail)
        #expect(entries[1].sourceName == "非常刀")
        #expect(entries[1].reason == "HTTP 410")
    }

    @Test func allFailedReportsEverySourceOnce() {
        let entries = PlaybackLogReporter.entries(
            title: "晴天", artist: "周杰伦", winner: nil,
            failures: [attempt("a", reason: "超时"), attempt("b", reason: "无结果"),
                       attempt("a", quality: "128k", reason: "HTTP 404")])
        #expect(entries.map(\.sourceName) == ["a", "b"])
        #expect(entries.allSatisfy { $0.result == .fail })
    }

    @Test func sameSongSourceResultDedupesWithinWindow() {
        final class Box: @unchecked Sendable { var batches: [[PlaybackLogEntry]] = [] }
        let box = Box()
        let reporter = PlaybackLogReporter { box.batches.append($0) }
        let entry = PlaybackLogEntry(
            title: "晴天", artist: "周杰伦", platform: "wy",
            sourceName: "fish_music", sourceManagedID: 3,
            result: .success, reason: "", quality: "flac")
        let start = Date()
        reporter.report([entry], now: start)
        reporter.report([entry], now: start.addingTimeInterval(30))
        #expect(box.batches.count == 1)
        reporter.report([entry], now: start.addingTimeInterval(61))
        #expect(box.batches.count == 2)
    }

    @Test func reasonsNeverCarryURLs() {
        #expect(PlaybackLogReporter.sanitize("failed https://cdn.example/song.mp3?token=x retry")
            == "failed retry")
        #expect(PlaybackLogReporter.sanitize("https://cdn.example/x") == "无结果")
        #expect(PlaybackLogReporter.reason(for: URLError(.timedOut)) == "超时")
    }

    @Test func entryEncodesServerFieldNames() throws {
        let entry = PlaybackLogEntry(
            title: "晴天", artist: "周杰伦", platform: "wy",
            sourceName: "fish_music", sourceManagedID: 3,
            result: .fail, reason: "HTTP 410", quality: "flac")
        let data = try JSONEncoder().encode(entry)
        let object = try #require(
            JSONSerialization.jsonObject(with: data) as? [String: Any])
        #expect(object["source_name"] as? String == "fish_music")
        #expect(object["source_managed_id"] as? Int == 3)
        #expect(object["result"] as? String == "fail")
        #expect(object["url"] == nil)
    }
}
