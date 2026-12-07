import Testing
@testable import CodaCore

@Suite("Automatic song cache limit")
struct AutomaticCacheLimitTests {
    @Test func staysAtTheSmallFixedPlaybackBudget() {
        #expect(AutomaticCacheLimit.megabytes(freeBytes: 100_000_000_000, cacheBytes: 0) == 256)
        #expect(AutomaticCacheLimit.megabytes(freeBytes: 5_000_000_000, cacheBytes: 0) == 256)
        #expect(AutomaticCacheLimit.megabytes(freeBytes: 900_000_000_000, cacheBytes: 10_000_000_000) == 256)
    }

    @Test func neverReachesIntoTheReservedSpace() {
        #expect(AutomaticCacheLimit.megabytes(freeBytes: 1_200_000_000, cacheBytes: 0) == 200)
        #expect(AutomaticCacheLimit.megabytes(freeBytes: 800_000_000, cacheBytes: 0) == 0)
        #expect(AutomaticCacheLimit.megabytes(freeBytes: -1, cacheBytes: -1) == 0)
    }
}
