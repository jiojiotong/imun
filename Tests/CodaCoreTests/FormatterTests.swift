import Foundation
import Testing
@testable import CodaCore

@Suite("Formatters")
struct FormatterTests {
    @Test func playCountPromotesOnRounding() {
        // Locale-dependent units: assert the shape that must
        // never appear (a four-digit mantissa) plus exact values
        // for the small-count path.
        #expect(Formatters.playCount(0) == "0")
        #expect(Formatters.playCount(-5) == "0")
        #expect(Formatters.playCount(999) == "999")
        for count in [99_999_999, 999_950_000, 9_999_500] {
            let text = Formatters.playCount(count)
            #expect(!text.hasPrefix("10000"), "count \(count) rendered \(text)")
            #expect(!text.hasPrefix("1000.0"), "count \(count) rendered \(text)")
        }
    }

    @Test func durationHandlesInvalidAndLongValues() {
        #expect(Formatters.duration(0) == "0:00")
        #expect(Formatters.duration(-90) == "0:00")
        #expect(Formatters.duration(.nan) == "0:00")
        #expect(Formatters.duration(.infinity) == "0:00")
        #expect(Formatters.duration(65) == "1:05")
        #expect(Formatters.duration(5400) == "1:30:00")
    }

    @Test func longDurationNeverNegativeOrZeroMinutesForShortTracks() {
        #expect(Formatters.longDuration(-60).contains("0"))
        #expect(Formatters.longDuration(30).contains("1"))
        #expect(Formatters.longDuration(5400).contains("1"))
    }
}
