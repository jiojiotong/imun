import Foundation

/// The app's on-disk homes, so every store spells the `<namespace>/…` folder once.
enum CodaDirectories {
    /// `~/Library/Application Support/<bundle identifier>/<sub>`, created on first use.
    static func applicationSupport(_ sub: String? = nil) -> URL {
        // tvOS: Application Support is not writable/persistent;
        // Caches is the only home (reclaimable by the system).
        #if os(tvOS)
        return directory(for: .cachesDirectory, sub: sub.map { "support/" + $0 } ?? "support")
        #else
        return directory(for: .applicationSupportDirectory, sub: sub)
        #endif
    }

    /// `~/Library/Caches/<bundle identifier>/<sub>`, created on first use.
    static func caches(_ sub: String? = nil) -> URL {
        directory(for: .cachesDirectory, sub: sub)
    }

    private static func directory(for base: FileManager.SearchPathDirectory, sub: String?) -> URL {
        var url = FileManager.default.urls(for: base, in: .userDomainMask)[0]
            .appendingPathComponent(CodaIdentity.namespace, isDirectory: true)
        if let sub { url.appendPathComponent(sub, isDirectory: true) }
        try? FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
        return url
    }
}
