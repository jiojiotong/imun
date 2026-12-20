import Foundation

/// Removes abandoned app-owned temporary files. Recent files are left alone
/// because they may belong to a live upload or network transfer. The decrypted
/// Qishui audio folder has its own age/size policy and is spared here.
enum TemporaryFileCleaner {
    static let automaticMaxAge: TimeInterval = 6 * 60 * 60

    /// Returns the number of bytes reclaimed. Symlinks are never followed or
    /// removed, and callers may protect additional in-use directories.
    @discardableResult
    static func purgeStale(
        root: URL = FileManager.default.temporaryDirectory,
        maxAge: TimeInterval = automaticMaxAge,
        sparing: [URL] = [QishuiAudio.directory],
        now: Date = Date()
    ) -> Int64 {
        let manager = FileManager.default
        let protectedPaths = Set(sparing.map { $0.standardizedFileURL.path })
        let cutoff = now.addingTimeInterval(-max(0, maxAge))
        var reclaimed: Int64 = 0

        func purge(_ url: URL, isRootChild: Bool = false) {
            let path = url.standardizedFileURL.path
            guard !protectedPaths.contains(path),
                  !protectedPaths.contains(where: { path == $0 || path.hasPrefix($0 + "/") }),
                  let values = try? url.resourceValues(forKeys: [
                    .isDirectoryKey, .isSymbolicLinkKey, .isRegularFileKey,
                    .contentModificationDateKey, .fileSizeKey
                  ]), values.isSymbolicLink != true else { return }

            if values.isDirectory == true {
                let children = (try? manager.contentsOfDirectory(
                    at: url, includingPropertiesForKeys: [
                        .isDirectoryKey, .isSymbolicLinkKey, .isRegularFileKey,
                        .contentModificationDateKey, .fileSizeKey
                    ])) ?? []
                for child in children { purge(child, isRootChild: false) }
                // Only reap empty folders that are themselves stale:
                // a folder created seconds ago by a live upload or
                // download staging area is empty precisely because
                // its owner has not written into it yet.
                if !isRootChild,
                   (values.contentModificationDate ?? .distantPast) < cutoff,
                   (try? manager.contentsOfDirectory(atPath: url.path))?.isEmpty == true {
                    try? manager.removeItem(at: url)
                }
            } else if values.isRegularFile == true,
                      (values.contentModificationDate ?? .distantPast) < cutoff {
                let bytes = Int64(max(0, values.fileSize ?? 0))
                do {
                    try manager.removeItem(at: url)
                    reclaimed += bytes
                } catch {
                    // A failed or concurrently-used file remains for the next pass.
                }
            }
        }

        for child in (try? manager.contentsOfDirectory(
            at: root, includingPropertiesForKeys: [
                .isDirectoryKey, .isSymbolicLinkKey, .isRegularFileKey,
                .contentModificationDateKey, .fileSizeKey
            ])) ?? [] {
            purge(child)
        }
        return reclaimed
    }
}
