import Foundation

enum StorageCategory: String, CaseIterable, Hashable {
    case imageCache, musicCache, downloads, appData
}

/// What sits inside the "应用数据" total, so the page can say what each part is
/// and offer to delete the parts that are safe to rebuild.
enum AppDataKind: String, CaseIterable, Hashable {
    case temporary, library, networkCache, analysis, models, diagnostics, offlineIndex, account, application, other

    /// Removing these only costs a refetch, a re-analysis or a re-download.
    var isDeletable: Bool {
        switch self {
        case .temporary, .library, .networkCache, .analysis, .models, .diagnostics: true
        default: false
        }
    }

    /// Kinds the current platform can produce.
    static var visible: [AppDataKind] {
        #if os(macOS)
        // The Mac temporary folder is shared with other apps, so it is not counted.
        allCases.filter { $0 != .temporary }
        #else
        allCases.filter { $0 != .analysis && $0 != .models }
        #endif
    }
}

/// One row of the storage breakdown: a cache or a part of app data.
enum StorageItem: Hashable {
    case cache(StorageCategory)
    case appData(AppDataKind)

    static var visible: [StorageItem] {
        [.cache(.musicCache), .cache(.imageCache)] + AppDataKind.visible.map { .appData($0) }
    }

    var isDeletable: Bool {
        switch self {
        // Only the two caches clear() actually empties. Downloads and
        // the app-data total used to claim deletable too, so a delete
        // on them silently did nothing.
        case .cache(.musicCache), .cache(.imageCache): true
        case .cache(_): false
        case .appData(let kind): kind.isDeletable
        }
    }
}

struct AppDataLocation: Hashable {
    let kind: AppDataKind
    let url: URL
}

struct AudioStorageFile {
    let url: URL
    let accountScope: String
}

struct DeviceStorageCapacity: Equatable {
    let total: Int64
    let available: Int64
    var used: Int64 { max(0, total - max(0, min(total, available))) }

    /// A single common denominator keeps every bar segment truthful.
    func fractions(appBytes: Int64) -> [Double] {
        guard total > 0 else { return [0, 0, 1] }
        let app = max(0, min(used, appBytes))
        let other = max(0, used - app)
        return [Double(app) / Double(total), Double(other) / Double(total), Double(total - used) / Double(total)]
    }
}

struct StorageUsageSnapshot {
    var bytes: [StorageCategory: Int64] = [:]
    var otherAccountDownloads: Int64 = 0
    var appData: [AppDataKind: Int64] = [:]
    var device: DeviceStorageCapacity?
    var partial = false
    var unavailableCategories: Set<StorageCategory> = []
    var measuredAt = Date()

    subscript(_ category: StorageCategory) -> Int64 { bytes[category] ?? 0 }
    var appBytes: Int64 {
        bytes.values.reduce(Int64(0)) { total, value in
            let (sum, overflow) = total.addingReportingOverflow(max(0, value))
            return overflow ? .max : sum
        }
    }
}

/// Scans only the app's own roots and bundle, never the global Caches folder.
/// It neither follows symlinks nor counts overlapping roots twice.
actor StorageUsageReader {
    let roots: [URL]
    let imageDirectory: URL
    let musicCacheDirectories: [URL]
    let downloadDirectory: URL
    let volumeURL: URL
    let appDataLocations: [AppDataLocation]

    init(roots: [URL], imageDirectory: URL, musicCacheDirectories: [URL], downloadDirectory: URL, volumeURL: URL,
         appDataLocations: [AppDataLocation] = []) {
        self.roots = roots
        self.imageDirectory = imageDirectory.standardizedFileURL
        self.musicCacheDirectories = musicCacheDirectories.map(\.standardizedFileURL)
        self.downloadDirectory = downloadDirectory.standardizedFileURL
        self.volumeURL = volumeURL
        self.appDataLocations = appDataLocations.map { .init(kind: $0.kind, url: $0.url.standardizedFileURL) }
    }

    func read(audioFiles: [AudioStorageFile], accountScope: String?) -> StorageUsageSnapshot {
        var snapshot = StorageUsageSnapshot()
        if let values = try? volumeURL.resourceValues(forKeys: [.volumeTotalCapacityKey, .volumeAvailableCapacityKey]),
           let total = values.volumeTotalCapacity, let available = values.volumeAvailableCapacity, total > 0 {
            snapshot.device = .init(total: Int64(total), available: Int64(available))
        }
        let assets = Dictionary(audioFiles.map { ($0.url.standardizedFileURL.path, $0) }, uniquingKeysWith: { first, _ in first })
        var visited: Set<String> = []
        let keys: Set<URLResourceKey> = [.isDirectoryKey, .isRegularFileKey, .isSymbolicLinkKey,
                                        .totalFileAllocatedSizeKey, .fileAllocatedSizeKey, .fileSizeKey]

        func count(_ url: URL) {
            let path = url.standardizedFileURL.path
            guard visited.insert(path).inserted else { return }
            do {
                let info = try url.resourceValues(forKeys: keys)
                guard info.isSymbolicLink != true, info.isRegularFile == true else { return }
                let size = Int64(max(0, info.totalFileAllocatedSize ?? info.fileAllocatedSize ?? info.fileSize ?? 0))
                let category: StorageCategory
                if Self.contains(url, in: imageDirectory) {
                    category = .imageCache
                } else if musicCacheDirectories.contains(where: { Self.contains(url, in: $0) }) {
                    category = .musicCache
                } else if let asset = assets[path] {
                    category = .downloads
                    if asset.accountScope != accountScope {
                        snapshot.otherAccountDownloads = Self.saturatingAdd(
                            snapshot.otherAccountDownloads, size)
                    }
                } else if Self.contains(url, in: downloadDirectory),
                          // Orphan audio files carry their format
                          // extension, not "audio" (that is the
                          // folder name); they were counted as
                          // app data instead of downloads.
                          ["mp3", "m4a", "flac", "resume"].contains(url.pathExtension.lowercased()) {
                    category = .downloads
                } else {
                    category = .appData
                    let kind = appDataLocations.first { Self.contains(url, in: $0.url) }?.kind ?? .other
                    snapshot.appData[kind] = Self.saturatingAdd(
                        snapshot.appData[kind, default: 0], size)
                }
                snapshot.bytes[category] = Self.saturatingAdd(
                    snapshot.bytes[category, default: 0], size)
            } catch {
                let error = error as NSError
                if error.domain != NSCocoaErrorDomain || error.code != NSFileReadNoSuchFileError { snapshot.partial = true }
            }
        }

        for root in roots {
            guard FileManager.default.fileExists(atPath: root.path) else { continue }
            if (try? root.resourceValues(forKeys: [.isSymbolicLinkKey]).isSymbolicLink) == true { continue }
            count(root)
            guard let files = FileManager.default.enumerator(at: root, includingPropertiesForKeys: Array(keys),
                options: [], errorHandler: { _, error in
                    if (error as NSError).code != NSFileReadNoSuchFileError { snapshot.partial = true }
                    return true
                }) else { continue }
            for case let url as URL in files {
                if (try? url.resourceValues(forKeys: [.isSymbolicLinkKey]).isSymbolicLink) == true {
                    files.skipDescendants()
                    continue
                }
                count(url)
            }
        }
        snapshot.measuredAt = Date()
        return snapshot
    }

    static func saturatingAdd(_ lhs: Int64, _ rhs: Int64) -> Int64 {
        let (sum, overflow) = lhs.addingReportingOverflow(max(0, rhs))
        return overflow ? .max : sum
    }

    private static func contains(_ url: URL, in root: URL) -> Bool {
        let path = url.standardizedFileURL.path
        if root.path == "/" { return path.hasPrefix("/") }
        return path == root.path || path.hasPrefix(root.path + "/")
    }
}
