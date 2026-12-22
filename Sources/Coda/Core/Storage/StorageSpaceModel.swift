import Foundation

@MainActor
final class StorageSpaceModel: ObservableObject {
    @Published private(set) var snapshot: StorageUsageSnapshot?
    @Published private(set) var isLoading = false
    @Published private(set) var isClearing = false
    @Published private(set) var clearingCategory: StorageCategory?
    @Published private(set) var message: String?
    /// A reload asked for while one was already running: the running
    /// scan may predate the change (a trim, a deletion) that prompted
    /// the request, so it must run once more instead of being dropped.
    private var reloadPending = false
    private var reloadPendingClearsMessage = false
    private let reader: StorageUsageReader
    private let audio: OfflineStore
    private let images: ImageCache
    private let accountScope: @MainActor () -> String?

    init(reader: StorageUsageReader? = nil, audio: OfflineStore = .shared, images: ImageCache = .shared,
         accountScope: @escaping @MainActor () -> String? = { AccountStore.shared.offlineScope }) {
        self.audio = audio
        self.images = images
        let musicCaches = Self.musicCacheDirectories
        self.reader = reader ?? StorageUsageReader(
            roots: CodaPaths.storageRoots + [images.directory, Bundle.main.bundleURL] + musicCaches,
            imageDirectory: images.directory, musicCacheDirectories: musicCaches,
            // The whole Offline root: orphan audio sits under
            // <scope>/audio, not under downloads/ (catalog+resume).
            downloadDirectory: audio.directory,
            volumeURL: CodaPaths.applicationSupport, appDataLocations: Self.appDataLocations)
        self.accountScope = accountScope
    }

    /// The song cache the player on this platform actually writes to.
    static var musicCacheDirectories: [URL] {
        // Decrypted Qishui songs are played from the temporary folder.
        #if os(macOS)
        [CodaDirectories.caches("Audio"), QishuiAudio.directory]
        #else
        [AudioCache.shared.directory, QishuiAudio.directory]
        #endif
    }

    /// Where each kind of app data lives. Paths not listed count as `.other`.
    static var appDataLocations: [AppDataLocation] {
        let support = CodaPaths.applicationSupport
        let network = CodaPaths.networkCache
        func at(_ kind: AppDataKind, _ base: URL, _ names: String...) -> [AppDataLocation] {
            names.map { AppDataLocation(kind: kind, url: base.appendingPathComponent($0)) }
        }
        #if os(iOS) || os(tvOS)
        let temporary = [AppDataLocation(kind: .temporary, url: FileManager.default.temporaryDirectory)]
        #else
        let temporary: [AppDataLocation] = []
        #endif
        return temporary
            + at(.library, support, "playlists", "platform-catalog.json")
            + at(.networkCache, network, "Cache.db", "Cache.db-shm", "Cache.db-wal", "fsCachedData")
            + at(.analysis, support, "Analysis")
            + at(.models, support, "Models")
            + at(.diagnostics, support, "Diagnostics", "seamtraces", "taps", "automix-feedback.jsonl")
            + at(.offlineIndex, support, "Offline")
            + at(.account, support, "cookies.json", "account-snapshot.json", "device-id")
            + [AppDataLocation(kind: .application, url: Bundle.main.bundleURL)]
    }

    @Published private(set) var clearingAppData: AppDataKind?

    /// Files written this recently may belong to a song that is playing or a
    /// download in flight, so clearing leaves them for the next time.
    static let inUseWindow: TimeInterval = 10 * 60

    func clear(_ item: StorageItem) async {
        switch item {
        case .cache(let category): await clear(category)
        case .appData(let kind): await clear(kind)
        }
    }

    /// Deletes one rebuildable kind of app data. Folders are emptied rather
    /// than removed, so stores that created them at launch keep writing.
    func clear(_ kind: AppDataKind) async {
        guard kind.isDeletable else { return }
        guard !isClearing, !isLoading else {
            message = String(localized: "正在计算存储空间，请稍后再删")
            return
        }
        isClearing = true
        clearingAppData = kind
        message = nil
        defer { isClearing = false; clearingAppData = nil }
        if kind == .networkCache { URLCache.shared.removeAllCachedResponses() }
        let urls = Self.appDataLocations.filter { $0.kind == kind }.map(\.url)
        let keepAfter: Date? = kind == .temporary ? Date().addingTimeInterval(-Self.inUseWindow) : nil
        let failed = await Task.detached(priority: .userInitiated) {
            Self.remove(urls, keepingModifiedAfter: keepAfter, sparing: kind == .temporary ? [QishuiAudio.directory] : [])
        }.value
        message = failed ? String(localized: "部分数据未能删除") : String(localized: "已删除\(kind.title)")
        isClearing = false; clearingAppData = nil
        await reload(clearMessage: false)
    }

    /// Empties folders and removes files. With a cutoff, recently written
    /// files are kept, and folders are entered rather than removed whole.
    nonisolated static func remove(_ urls: [URL], keepingModifiedAfter cutoff: Date? = nil, sparing: [URL] = []) -> Bool {
        let manager = FileManager.default
        let spared = Set(sparing.map(\.standardizedFileURL.path))
        var failed = false
        func delete(_ target: URL) {
            do { try manager.removeItem(at: target) } catch {
                if (error as NSError).code != NSFileNoSuchFileError { failed = true }
            }
        }
        @discardableResult
        func empty(_ directory: URL) -> Int {
            let keys: [URLResourceKey] = [.isDirectoryKey, .isSymbolicLinkKey, .contentModificationDateKey]
            let children: [URL]
            do {
                children = try manager.contentsOfDirectory(at: directory, includingPropertiesForKeys: keys)
            } catch {
                // A folder that cannot even be listed (permissions)
                // was reported as emptied: the page said 已删除
                // over data that is all still there. Vanishing
                // mid-clear is the one benign failure.
                if (error as NSError).code != NSFileNoSuchFileError { failed = true }
                return 0
            }
            for child in children {
                guard !spared.contains(child.standardizedFileURL.path) else { continue }
                let info = try? child.resourceValues(forKeys: Set(keys))
                guard let cutoff else { delete(child); continue }
                if info?.isDirectory == true, info?.isSymbolicLink != true {
                    let childCount = empty(child)
                    // A folder created seconds ago and still empty
                    // is staging its owner has not written into
                    // yet; reap it only once it is itself stale.
                    // One emptied by this pass goes regardless.
                    if childCount > 0
                        || (info?.contentModificationDate ?? .distantFuture) < cutoff,
                       (try? manager.contentsOfDirectory(atPath: child.path))?.isEmpty == true { try? manager.removeItem(at: child) }
                } else if (info?.contentModificationDate ?? .distantFuture) < cutoff {
                    delete(child)
                }
            }
            return children.count
        }
        for url in urls {
            // A symlink at a known location must not empty its target:
            // fileExists follows the link and reports a directory.
            // Removing the link itself is the whole job. Checked
            // before existence: a dangling symlink fails fileExists
            // and used to survive a "deleted" report.
            if (try? url.resourceValues(forKeys: [.isSymbolicLinkKey]))?.isSymbolicLink == true {
                delete(url)
                continue
            }
            var isDirectory: ObjCBool = false
            guard manager.fileExists(atPath: url.path, isDirectory: &isDirectory) else { continue }
            if isDirectory.boolValue { empty(url) } else { delete(url) }
        }
        return failed
    }

    #if os(iOS) || os(tvOS)
    /// Trim the song cache to the chosen limit, surfacing failure
    /// on the page instead of swallowing it in the view's task.
    func enforceAudioCacheLimit(_ limitMB: Int) async {
        do { try await AudioCache.shared.enforce(maximumSizeMB: limitMB) }
        catch { message = String(localized: "歌曲缓存裁剪失败，占用可能高于上限") }
    }
    #endif

    func reload(clearMessage: Bool = true) async {
        // A scan during a clear reads a half-deleted tree and
        // its message/snapshot landed over the clear's result;
        // queue it behind the clear instead (the clear's own
        // reload then drains the pending flag).
        guard !isClearing else {
            reloadPending = true
            reloadPendingClearsMessage = reloadPendingClearsMessage || clearMessage
            return
        }
        guard !isLoading else {
            reloadPending = true
            reloadPendingClearsMessage = reloadPendingClearsMessage || clearMessage
            return
        }
        if clearMessage { message = nil }
        isLoading = true
        defer {
            isLoading = false
            if reloadPending {
                reloadPending = false
                let clears = reloadPendingClearsMessage
                reloadPendingClearsMessage = false
                Task { await reload(clearMessage: clears) }
            }
        }
        var trimFailed = false
        #if os(iOS) || os(tvOS)
        _ = TemporaryFileCleaner.purgeStale()
        // A failed trim used to be swallowed: the page kept
        // showing an over-limit image cache with no hint why
        // reopening storage never shrank it.
        do { try await images.enforceDiskLimit() }
        catch { trimFailed = true }
        #endif
        do {
            let files = try await audio.storageFiles()
            snapshot = await reader.read(audioFiles: files, accountScope: accountScope())
            if trimFailed, message == nil {
                message = String(localized: "图片缓存裁剪失败，占用可能高于上限")
            }
        } catch {
            // Image usage remains useful when the audio index cannot be read.
            var result = await reader.read(audioFiles: [], accountScope: accountScope())
            result.partial = true
            result.unavailableCategories = [.musicCache, .downloads, .appData]
            snapshot = result
            message = String(localized: "部分存储信息不可用")
        }
    }

    func clear(_ category: StorageCategory) async {
        guard !isClearing, !isLoading else {
            message = String(localized: "正在计算存储空间，请稍后再删")
            return
        }
        isClearing = true
        clearingCategory = category
        message = nil
        defer { isClearing = false; clearingCategory = nil }
        do {
            switch category {
            case .imageCache:
                try await images.clear()
                message = String(localized: "图片缓存已清除")
            case .musicCache:
                #if os(macOS)
                await EngineAudioCache.shared.removeAll()
                #else
                try await AudioCache.shared.clear()
                #endif
                let cutoff = Date().addingTimeInterval(-Self.inUseWindow)
                let removeFailed = await Task.detached(priority: .userInitiated) {
                    Self.remove([QishuiAudio.directory], keepingModifiedAfter: cutoff)
                }.value
                await DownloadManager.shared.refreshCachedTracks()
                // The staged-audio sweep's failure used to be
                // discarded and the page still claimed 已清除.
                message = removeFailed
                    ? String(localized: "部分歌曲缓存未能删除")
                    : String(localized: "歌曲缓存已清除")
            default:
                // Downloads / app-data totals are managed elsewhere;
                // say so instead of silently swallowing the delete.
                message = String(localized: "这一项不能在这里删除")
                return
            }
        } catch { message = String(localized: "缓存清除失败") }
        isClearing = false; clearingCategory = nil
        await reload(clearMessage: false)
    }
}
