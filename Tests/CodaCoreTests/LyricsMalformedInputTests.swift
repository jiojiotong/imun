import Foundation
import Testing
@testable import CodaCore

@Suite struct LyricsMalformedInputTests {
    @Test func lrcOffsetShiftsLinesAndClampsAtZero() {
        let lines = TimedLyricParser.parseLRC(
            "[offset:+500]\n[00:00.20]early\n[00:10.00]later")
        #expect(lines.map(\.text) == ["early", "later"])
        #expect(lines[0].time == 0)
        #expect(abs(lines[1].time - 9.5) < 0.001)
    }

    @Test func enhancedLRCWordTagsAreNotShownLiterally() {
        let lines = TimedLyricParser.parseLRC(
            "[00:01.00]<00:01.00>hello <00:01.50>world")
        #expect(lines.first?.text == "hello world")
    }

    @Test func yrcOutOfOrderAndNegativeTimingsAreSanitized() {
        let lines = TimedLyricParser.parseYRC(
            "[-1000,-500](5000,1000,0)first(2000,999999,0)second")
        #expect(lines.count == 1)
        #expect(lines[0].time == 0)
        #expect(lines[0].duration == nil)
        #expect(lines[0].syllables.map(\.startTime) == [5, 5])
        #expect(lines[0].syllables[1].endTime <= 65)
    }

    @Test func overlongLyricLineIsBounded() {
        let long = String(repeating: "a", count: 50_000)
        let lines = TimedLyricParser.parseLRC("[00:01.00]\(long)")
        #expect(lines.first?.text.count == 2_000)
    }

    @Test func qrcKeepsUntimedParenthesisedAndTrailingText() {
        let normalized = QRCLyricNormalizer.normalize(
            "[1000,2000](Yeah)hello(1000,500) world(1500,500)again")
        let lines = TimedLyricParser.parseYRC(normalized)
        #expect(lines.first?.text == "(Yeah)hello worldagain")
    }

    @Test func storedLyricsOfflineServingRules() throws {
        let response = try JSONDecoder().decode(
            LyricResponse.self, from: Data("{}".utf8))
        let automatic = OfflineMetadataStore.StoredLyrics(
            requestedSource: .automatic, resolvedSource: .qqMusic,
            response: response)
        #expect(automatic.canServeOffline(.kugou))
        let manual = OfflineMetadataStore.StoredLyrics(
            requestedSource: .qqMusic, resolvedSource: .qqMusic,
            response: response)
        #expect(manual.canServeOffline(.automatic))
        #expect(manual.canServeOffline(.qqMusic))
        #expect(!manual.canServeOffline(.kugou))
    }
}
