import Foundation

/// The song cache limit when the listener leaves sizing to the app.
/// Playback buffering is intentionally bounded so high-bitrate songs cannot
/// consume gigabytes of application storage. The last gigabyte of the disk is
/// still reserved for the system.
enum AutomaticCacheLimit {
    static let minimumMB = 0
    static let maximumMB = 256
    /// Space the cache never eats into, so the device keeps working.
    static let reserveBytes: Int64 = 1_000_000_000
    /// How long a computed limit is trusted before free space is read again.
    static let refreshInterval: TimeInterval = 600

    static func megabytes(freeBytes: Int64, cacheBytes: Int64) -> Int {
        // Keep the limit fixed. Adding the current cache size back into the
        // allowance used to turn a few songs into a multi-gigabyte cache.
        _ = cacheBytes
        let allowance = max(0, freeBytes - reserveBytes) / 1_000_000
        return Int(min(Int64(maximumMB), allowance))
    }

    static func freeBytes() -> Int64 {
        guard let volume = FileManager.default
            .urls(for: .cachesDirectory, in: .userDomainMask).first else { return 0 }
        #if os(tvOS)
        // The important/opportunistic-usage capacity keys are unavailable
        // on tvOS; the plain available capacity is the only reading.
        let values = try? volume.resourceValues(forKeys: [.volumeAvailableCapacityKey])
        return Int64(values?.volumeAvailableCapacity ?? 0)
        #else
        let values = try? volume.resourceValues(forKeys: [.volumeAvailableCapacityForImportantUsageKey, .volumeAvailableCapacityKey])
        // A reported 0 for important usage is "unknown" on some
        // volumes, not a full disk: falling through to the plain
        // available capacity avoids pinning the cache limit to 0
        // (which trims the whole song cache) on a healthy device.
        if let important = values?.volumeAvailableCapacityForImportantUsage, important > 0 {
            return important
        }
        return Int64(values?.volumeAvailableCapacity ?? 0)
        #endif
    }
}

extension SettingsManager {
    /// The automatic limit last computed, so starting a song does not scan
    /// the cache every time.
    @MainActor private static var automaticLimit: (megabytes: Int, at: Date)?

    /// The limit the song cache is held to right now.
    func effectiveAudioCacheSizeMB(refresh: Bool = false) async -> Int {
        guard audioCacheAutomatic else { return audioCacheSizeMB }
        // A clock set backwards makes the interval negative, which
        // used to count as "fresh" until real time caught up.
        let knownAge = Self.automaticLimit.map { Date().timeIntervalSince($0.at) }
        if !refresh, let known = Self.automaticLimit, let knownAge,
           knownAge >= 0, knownAge < AutomaticCacheLimit.refreshInterval {
            return known.megabytes
        }
        let used = (try? await AudioCache.shared.usage().bytes) ?? 0
        let megabytes = AutomaticCacheLimit.megabytes(freeBytes: AutomaticCacheLimit.freeBytes(), cacheBytes: used)
        Self.automaticLimit = (megabytes, Date())
        return megabytes
    }
}
