import CryptoKit
import Foundation
import ImageIO
import SwiftUI

/// Two-tier (memory + disk) image cache with in-flight request coalescing.
actor ImageCache {
    static let shared = ImageCache()
    #if os(iOS) || os(tvOS)
    static let defaultMaximumDiskBytes: Int64 = 128_000_000
    #else
    static let defaultMaximumDiskBytes: Int64 = 256 * 1_024 * 1_024
    #endif
    typealias CachedImageHandler = @MainActor @Sendable (PlatformImage) -> Void

    private final class Entry {
        let image: PlatformImage
        let fetchedAt: Date
        init(_ image: PlatformImage, fetchedAt: Date) { self.image = image; self.fetchedAt = fetchedAt }
    }
    private nonisolated(unsafe) let memory = NSCache<NSString, Entry>()
    private nonisolated let lifetime: TimeInterval
    private let maximumDiskBytes: Int64
    private nonisolated let now: @Sendable () -> Date
    private var diskBytes: Int64?
    nonisolated let directory: URL
    private let session: URLSession
    private let offlineArtwork: @Sendable (URL) async -> Data?
    private var generation: UInt64 = 0
    private struct Request {
        let generation: UInt64
        let task: Task<PlatformImage?, Never>
        var preview: PlatformImage?
        /// Callers still waiting on this load. A fast scroll cancels
        /// row tasks wholesale; when the last waiter leaves, the
        /// shared load is cancelled too instead of downloading every
        /// cover the scroll merely passed over.
        var waiters: Int
    }
    private var inflight: [String: Request] = [:]
    /// Definitive failures (404/410, undecodable body) by URL, so a
    /// broken cover in a long list is not refetched -- twice, with
    /// the retry sleep -- on every row appearance. Transient
    /// network errors are never recorded: they must not suppress
    /// the next retry.
    private var failures: [String: Date] = [:]
    private static let failureLifetime: TimeInterval = 300
    /// Network fetches were unbounded: a fast scroll through a
    /// long list started a download per distinct cover, each
    /// landing whole in memory via session.data. Cap concurrent
    /// fetches (disk/offline hits are not gated) and cap the
    /// body size while it streams in.
    private static let maximumConcurrentDownloads = 6
    private static let maximumDownloadBytes = 32_000_000
    private var downloadPermits = ImageCache.maximumConcurrentDownloads
    /// (id, load key, priority, continuation). Priority waiters
    /// -- the now-playing / lock-screen artwork -- take the
    /// next permit ahead of row thumbnails queued by a scroll:
    /// FIFO made the current song's cover wait behind every
    /// cover the list had merely passed over.
    private var downloadWaiters: [(UUID, String, Bool, CheckedContinuation<Bool, Never>)] = []

    private func acquireDownloadPermit(priority: Bool, key: String) async -> Bool {
        if downloadPermits > 0 {
            downloadPermits -= 1
            return true
        }
        let id = UUID()
        return await withTaskCancellationHandler {
            await withCheckedContinuation { continuation in
                if Task.isCancelled {
                    continuation.resume(returning: false)
                } else {
                    downloadWaiters.append((id, key, priority, continuation))
                }
            }
        } onCancel: {
            Task { await self.cancelDownloadWaiter(id) }
        }
    }

    /// A priority caller joining an already-queued load boosts
    /// that load's permit wait instead of queueing behind it.
    private func boostDownloadWaiter(key: String) {
        if let index = downloadWaiters.firstIndex(where: { $0.1 == key }) {
            downloadWaiters[index].2 = true
        }
    }

    private func cancelDownloadWaiter(_ id: UUID) {
        guard let index = downloadWaiters.firstIndex(where: { $0.0 == id })
        else { return }
        downloadWaiters.remove(at: index).3.resume(returning: false)
    }

    private func releaseDownloadPermit() {
        if downloadWaiters.isEmpty {
            downloadPermits += 1
        } else {
            // Priority first, then longest waiter.
            let index = downloadWaiters.firstIndex(where: { $0.2 }) ?? 0
            downloadWaiters.remove(at: index).3.resume(returning: true)
        }
    }

    private func fetchCapped(_ request: URLRequest)
        async -> ImageCacheFetchOutcome {
        await CappedImageDownload.fetch(
            request, configuration: session.configuration,
            limit: Self.maximumDownloadBytes)
    }

    init(directory: URL = CodaPaths.imageCache, session: URLSession = .shared,
         lifetime: TimeInterval = 30 * 86_400, maximumDiskBytes: Int64 = ImageCache.defaultMaximumDiskBytes,
         now: @escaping @Sendable () -> Date = { Date() },
         offlineArtwork: @escaping @Sendable (URL) async -> Data? = { await ImageCache.loadOfflineArtwork(for: $0) }) {
        self.directory = directory
        self.session = session
        self.offlineArtwork = offlineArtwork
        self.lifetime = lifetime
        self.maximumDiskBytes = max(0, maximumDiskBytes)
        self.now = now
        #if os(macOS)
        // Small decoded covers for a large playlist can fit within the byte
        // budget; avoid evicting them after scrolling only a few hundred songs.
        memory.countLimit = 2_000
        #else
        memory.countLimit = 300
        #endif
        memory.totalCostLimit = 64 * 1024 * 1024
        try? FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
    }

    private static func loadOfflineArtwork(for url: URL) async -> Data? {
        guard let scope = await MainActor.run(body: { AccountStore.shared.offlineScope }) else { return nil }
        return await OfflineMetadataStore.shared.artwork(url: url, scope: scope)
    }

    /// Surface local pixels before waiting for a larger version. The returned
    /// image still prefers the requested resolution, including after reconnect.
    func image(for url: URL, priority: Bool = false,
               onCachedImage: CachedImageHandler? = nil) async -> PlatformImage? {
        if let cached = cachedImage(for: url) { return cached }
        guard !Task.isCancelled else { return nil }
        let key = url.absoluteString
        if let failedAt = failures[key], now().timeIntervalSince(failedAt) < Self.failureLifetime {
            // A stale resident copy still beats a placeholder.
            return memory.object(forKey: key as NSString)?.image
        }
        let sourceURL = url.imageSourceURL
        let requestGeneration = generation
        if let existing = inflight[key], existing.generation == requestGeneration {
            if priority { boostDownloadWaiter(key: key) }
            inflight[key]?.waiters += 1
            if let onCachedImage, let preview = existing.preview { await onCachedImage(preview) }
            return await awaitLoad(existing.task, key: key, generation: requestGeneration)
        }
        // Register the complete load before its first actor hop. Recycled rows
        // requesting the same cover share disk I/O and decoding as well as HTTP.
        let task = Task<PlatformImage?, Never> { [self] in
            if diskBytes == nil { try? trimDisk() }
            let resident = memory.object(forKey: url.absoluteString as NSString)
            let diskKey = Self.cacheKey(for: sourceURL)
            let exact = diskImage(for: diskKey, requestedURL: url)
            let fileURL = directory.appendingPathComponent(diskKey)
            let fetchedAt = (try? fileURL.resourceValues(forKeys: [.contentModificationDateKey]))?.contentModificationDate
            if let exact, let fetchedAt, isFresh(fetchedAt) {
                touch(fileURL)
                store(exact, url: url, fetchedAt: fetchedAt, generation: requestGeneration)
                return exact
            }
            // Probe other sizes once per load; a failed network request can
            // reuse this decoded preview instead of repeating the disk probes.
            let preview = resident?.image ?? exact ?? cachedVariant(for: url)
            if inflight[key]?.generation == requestGeneration { inflight[key]?.preview = preview }
            if let onCachedImage, let preview { await onCachedImage(preview) }
            let offline = await offlineArtwork(sourceURL).flatMap { Self.decode($0, for: url) }
            if exact == nil, resident == nil, let offline {
                if Self.thumbnailLimit(for: url).map({ Self.longestPixelDimension(offline) >= $0 }) ?? true {
                    store(offline, url: url, fetchedAt: now(), generation: requestGeneration)
                    return offline
                }
                if inflight[key]?.generation == requestGeneration { inflight[key]?.preview = offline }
                if let onCachedImage { await onCachedImage(offline) }
                // Offline art may be a small retained thumbnail. Keep it as
                // fallback while fetching the actual requested CDN resource.
            }
            let stale = resident?.image ?? exact ?? offline ?? preview
            var request = URLRequest(url: sourceURL)
            if stale != nil { request.cachePolicy = .reloadIgnoringLocalCacheData }
            guard await acquireDownloadPermit(priority: priority, key: key) else { return stale }
            if Task.isCancelled {
                releaseDownloadPermit()
                return stale
            }
            var outcome = await fetchCapped(request)
            if case .failed = outcome, !Task.isCancelled {
                // Release the permit during the retry sleep: a
                // failing cover held one of six download slots
                // idle for a second while visible rows queued.
                releaseDownloadPermit()
                try? await Task.sleep(for: .seconds(1))
                // A cancelled load must not spend a second download
                // (and another permit wait) nobody is waiting for.
                guard !Task.isCancelled,
                      await acquireDownloadPermit(priority: priority, key: key)
                else { return stale }
                if Task.isCancelled {
                    releaseDownloadPermit()
                    return stale
                }
                outcome = await fetchCapped(request)
            }
            releaseDownloadPermit()
            if Task.isCancelled { return stale }
            if case .tooLarge = outcome {
                // Definitive: refetching the same oversized body
                // per row appearance is pure waste.
                if generation == requestGeneration { recordFailure(key) }
                return stale
            }
            guard case .success(let data, let response) = outcome
            else { return stale }
            let status = (response as? HTTPURLResponse)?.statusCode
            if let status, !(200..<300).contains(status) {
                // 401/403 on a signed cover URL is as definitive for
                // this exact URL as 404: the signature will not heal
                // by refetching it on every row appearance.
                if [401, 403, 404, 410].contains(status), generation == requestGeneration {
                    recordFailure(key)
                }
                return stale
            }
            guard let image = Self.decode(data, for: url) else {
                if generation == requestGeneration { recordFailure(key) }
                return stale
            }
            failures[key] = nil
            if generation == requestGeneration {
                // A multi-megabyte original still displays (decoded
                // bounded below) but must not evict the whole disk
                // cache for one cover.
                if data.count <= 24_000_000 { write(data, to: fileURL) }
                store(image, url: url, fetchedAt: now(), generation: requestGeneration)
            }
            return image
        }
        inflight[key] = Request(generation: requestGeneration, task: task, preview: nil, waiters: 1)
        let result = await awaitLoad(task, key: key, generation: requestGeneration)
        if inflight[key]?.generation == requestGeneration { inflight[key] = nil }
        // Smaller fallbacks must not prevent a later resolution upgrade.
        return result
    }

    private func awaitLoad(_ task: Task<PlatformImage?, Never>, key: String,
                           generation: UInt64) async -> PlatformImage? {
        await withTaskCancellationHandler {
            await task.value
        } onCancel: {
            Task { await self.leaveLoad(key: key, generation: generation) }
        }
    }

    private func leaveLoad(key: String, generation: UInt64) {
        guard var request = inflight[key], request.generation == generation else { return }
        request.waiters -= 1
        if request.waiters <= 0 {
            inflight[key] = nil
            request.task.cancel()
        } else {
            inflight[key] = request
        }
    }

    /// Account switch / logout: resident covers (avatars, private
    /// playlist art) and failure records belong to the old account's
    /// browsing. Disk entries are public CDN resources keyed by URL
    /// and stay; scoped offline artwork lives in its own store.
    /// The generation bump keeps in-flight old-account loads from
    /// refilling memory afterwards.
    func accountDidChange() {
        generation += 1
        failures = [:]
        memory.removeAllObjects()
    }

    private func recordFailure(_ key: String) {
        failures[key] = now()
        if failures.count > 512 {
            let cutoff = now().addingTimeInterval(-Self.failureLifetime)
            failures = failures.filter { $0.value >= cutoff }
            while failures.count > 512,
                  let oldest = failures.min(by: { $0.value < $1.value })?.key {
                failures[oldest] = nil
            }
        }
    }

    private nonisolated func isFresh(_ fetchedAt: Date) -> Bool {
        let age = now().timeIntervalSince(fetchedAt)
        return age >= 0 && age < lifetime
    }

    private func store(_ image: PlatformImage, url: URL, fetchedAt: Date, generation: UInt64) {
        guard self.generation == generation else { return }
        let pixels = image.size.width * image.size.height * 4
        memory.setObject(Entry(image, fetchedAt: fetchedAt), forKey: url.absoluteString as NSString,
                         cost: pixels.isFinite ? Int(min(max(pixels, 0), 64 * 1024 * 1024)) : 0)
    }

    private func touch(_ url: URL) {
        var values = URLResourceValues()
        values.contentAccessDate = now()
        var url = url
        try? url.setResourceValues(values)
    }

    private func write(_ data: Data, to url: URL) {
        do {
            let oldSize = (try? url.resourceValues(forKeys: [.fileSizeKey]).fileSize) ?? 0
            try data.write(to: url, options: .atomic)
            try FileManager.default.setAttributes([.modificationDate: now()], ofItemAtPath: url.path)
            touch(url)
            if let diskBytes { self.diskBytes = diskBytes - Int64(oldSize) + Int64(data.count) }
            if diskBytes.map({ $0 > maximumDiskBytes }) ?? true { try trimDisk() }
        } catch {
            // A failed disk write must not prevent displaying the fetched image.
            diskBytes = nil
        }
    }

    /// Trims old disk entries even when no new image is being written. This
    /// matters after an upgrade lowers the limit or after a long browsing run.
    func enforceDiskLimit() throws {
        try trimDisk()
    }

    private func trimDisk() throws {
        let files = try FileManager.default.contentsOfDirectory(at: directory,
            includingPropertiesForKeys: [.fileSizeKey, .contentAccessDateKey, .contentModificationDateKey, .isRegularFileKey])
        let entries = try files.compactMap { url -> (URL, Int64, Date)? in
            let values = try url.resourceValues(forKeys: [.fileSizeKey, .contentAccessDateKey, .contentModificationDateKey, .isRegularFileKey])
            guard values.isRegularFile == true else { return nil }
            return (url, Int64(values.fileSize ?? 0), values.contentAccessDate ?? values.contentModificationDate ?? .distantPast)
        }
        var bytes = entries.reduce(Int64(0)) { $0 + $1.1 }
        for (url, size, _) in entries.sorted(by: { $0.2 < $1.2 }) where bytes > maximumDiskBytes {
            try FileManager.default.removeItem(at: url)
            bytes -= size
        }
        diskBytes = bytes
    }

    private func diskImage(for key: String, requestedURL: URL) -> PlatformImage? {
        // Decode straight from the file: reading a multi-megabyte
        // original into Data first doubled the peak for a thumbnail.
        let fileURL = directory.appendingPathComponent(key)
        guard let source = CGImageSourceCreateWithURL(fileURL as CFURL, [
            kCGImageSourceShouldCache: false,
        ] as CFDictionary) else { return nil }
        return Self.decode(source, for: requestedURL)
    }

    private static func longestPixelDimension(_ image: PlatformImage) -> Int {
        #if os(macOS)
        guard let pixels = image.cgImage(forProposedRect: nil, context: nil, hints: nil) else { return 0 }
        #else
        guard let pixels = image.cgImage else { return 0 }
        #endif
        return max(pixels.width, pixels.height)
    }

    private static func thumbnailLimit(for url: URL) -> Int? {
        // A size hint is caller/server input, not a budget: an
        // oversized param=99999y99999 must not become a decode
        // allocation. 2048 covers full-screen artwork.
        if let limit = url.localImagePixelLimit { return min(limit, 2048) }
        guard let value = URLComponents(url: url, resolvingAgainstBaseURL: false)?
            .queryItems?.first(where: { $0.name == "param" })?.value else { return nil }
        let dimensions = value.split(separator: "y", omittingEmptySubsequences: false)
        guard dimensions.count == 2, let width = Int(dimensions[0]), let height = Int(dimensions[1]),
              width > 0, height > 0 else { return nil }
        return min(max(width, height), 2048)
    }

    /// A CDN size hint is not a decode limit: offline artwork and older cache
    /// variants can contain the original cover. Decode thumbnails on this
    /// actor before SwiftUI displays them, with a bounded pixel allocation.
    private static func decode(_ data: Data, for url: URL) -> PlatformImage? {
        guard let source = CGImageSourceCreateWithData(data as CFData, [
            kCGImageSourceShouldCache: false,
        ] as CFDictionary) else { return nil }
        return decode(source, for: url)
    }

    private static func decode(_ source: CGImageSource, for url: URL) -> PlatformImage? {
        // Unbounded covers are decoded here too. `PlatformImage(data:)`
        // defers decoding to the first draw, which lands on the main
        // thread while the page is scrolling, at the original's full
        // dimensions. A body ImageIO cannot thumbnail is treated as
        // a broken cover (negative-cached by the caller) rather
        // than handed to SwiftUI to decode unbounded.
        let limit = thumbnailLimit(for: url) ?? 2048
        let options: [CFString: Any] = [
            kCGImageSourceCreateThumbnailFromImageAlways: true,
            kCGImageSourceCreateThumbnailWithTransform: true,
            kCGImageSourceShouldCacheImmediately: true,
            kCGImageSourceThumbnailMaxPixelSize: limit,
        ]
        guard let image = CGImageSourceCreateThumbnailAtIndex(source, 0, options as CFDictionary) else {
            return nil
        }
        return platformImage(image)
    }

    private static func platformImage(_ image: CGImage) -> PlatformImage {
        #if os(macOS)
        return PlatformImage(cgImage: image, size: NSSize(width: image.width, height: image.height))
        #else
        return PlatformImage(cgImage: image)
        #endif
    }

    private static func preview(_ image: PlatformImage, for url: URL) -> PlatformImage? {
        guard let limit = thumbnailLimit(for: url) else { return image }
        #if os(macOS)
        guard let pixels = image.cgImage(forProposedRect: nil, context: nil, hints: nil) else { return nil }
        #else
        guard let pixels = image.cgImage else { return nil }
        #endif
        guard max(pixels.width, pixels.height) > limit else { return image }
        let scale = Double(limit) / Double(max(pixels.width, pixels.height))
        let width = max(1, Int(Double(pixels.width) * scale))
        let height = max(1, Int(Double(pixels.height) * scale))
        guard let context = CGContext(data: nil, width: width, height: height, bitsPerComponent: 8,
            bytesPerRow: 0, space: CGColorSpaceCreateDeviceRGB(),
            bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else { return nil }
        context.interpolationQuality = .high
        context.draw(pixels, in: CGRect(x: 0, y: 0, width: width, height: height))
        guard let thumbnail = context.makeImage() else { return nil }
        #if os(macOS)
        return platformImage(thumbnail)
        #else
        return PlatformImage(cgImage: thumbnail, scale: 1, orientation: image.imageOrientation)
        #endif
    }

    private func cachedVariant(for url: URL) -> PlatformImage? {
        guard var components = URLComponents(url: url, resolvingAgainstBaseURL: false),
              components.queryItems?.contains(where: { $0.name == "param" }) == true else { return nil }
        let otherItems = components.queryItems?.filter { $0.name != "param" } ?? []
        // Sizes used by app surfaces, including existing on-disk caches from
        // before cross-size fallback. Probe largest first without a disk scan.
        let sizes = [1024, 768, 640, 512, 384, 256, 160, 128, 120, 96, 80, 64, 48]
        for size in [nil] + sizes.map(Optional.some) {
            components.queryItems = otherItems + (size.map { [URLQueryItem(name: "param", value: "\($0)y\($0)")] } ?? [])
            if components.queryItems?.isEmpty == true { components.queryItems = nil }
            guard let candidate = components.url, candidate != url else { continue }
            if let entry = memory.object(forKey: candidate.absoluteString as NSString),
               let preview = Self.preview(entry.image, for: url) { return preview }
            let key = Self.cacheKey(for: candidate)
            if let image = diskImage(for: key, requestedURL: url) { return image }
        }
        return nil
    }

    func usage() throws -> CacheUsage {
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let files = try FileManager.default.contentsOfDirectory(at: directory, includingPropertiesForKeys: [.fileSizeKey])
        let bytes = files.reduce(Int64(0)) { total, file in
            total + Int64((try? file.resourceValues(forKeys: [.fileSizeKey]).fileSize) ?? 0)
        }
        return CacheUsage(bytes: bytes)
    }

    /// Existing views may finish loading their image, but requests started
    /// before the clear cannot refill either disk or memory caches afterwards.
    func clear() throws {
        generation += 1
        failures = [:]
        memory.removeAllObjects()
        do {
            if FileManager.default.fileExists(atPath: directory.path) {
                let info = try directory.resourceValues(forKeys: [.isDirectoryKey, .isSymbolicLinkKey])
                guard info.isDirectory == true, info.isSymbolicLink != true else { throw OfflineAudioError.invalidResource }
                try FileManager.default.removeItem(at: directory)
            }
            try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        } catch {
            // The disk still holds (some of) the cache: claiming
            // 0 bytes made write() accounting go negative and
            // skip the trim that would have enforced the limit.
            diskBytes = nil
            throw error
        }
        diskBytes = 0
    }

    /// Synchronous in-memory lookup — safe off the actor (`NSCache` is
    /// thread-safe). Returns nil unless the image is resident in memory; use
    /// `image(for:)` for disk/network loads.
    nonisolated func cachedImage(for url: URL) -> PlatformImage? {
        // Hashing is only necessary for disk filenames, not hot row lookups.
        guard let entry = memory.object(forKey: url.absoluteString as NSString), isFresh(entry.fetchedAt) else { return nil }
        return entry.image
    }

    private static func cacheKey(for url: URL) -> String {
        let digest = Insecure.MD5.hash(data: Data(url.absoluteString.utf8))
        return digest.map { String(format: "%02x", $0) }.joined()
    }
}

/// Keep pixels bound to their source, even while SwiftUI reuses a view for a
/// different URL or a cancelled request finishes after the next one starts.
struct CachedImageState {
    private(set) var url: URL?
    private var image: PlatformImage?

    init(url: URL? = nil, image: PlatformImage? = nil) {
        self.url = url
        self.image = image
    }

    func image(for url: URL?) -> PlatformImage? {
        guard let url, self.url == url else { return nil }
        return image
    }

    mutating func finish(_ image: PlatformImage?, for url: URL) {
        guard self.url == url else { return }
        self.image = image
    }
}

/// AsyncImage replacement backed by `ImageCache`, with a crossfade reveal.
struct CachedAsyncImage<Placeholder: View>: View {
    let url: URL?
    var animated: Bool = true
    @ViewBuilder var placeholder: () -> Placeholder

    @State private var imageState: CachedImageState

    init(url: URL?, animated: Bool = true,
         @ViewBuilder placeholder: @escaping () -> Placeholder) {
        self.url = url
        self.animated = animated
        self.placeholder = placeholder
        // Seed from the in-memory cache so a re-created view (e.g. the iOS 26
        // tab-bar accessory rebuilt on a tab switch, #46) shows already-decoded
        // artwork immediately instead of flashing the placeholder.
        let seeded = url.flatMap { ImageCache.shared.cachedImage(for: $0) }
        _imageState = State(initialValue: CachedImageState(url: url, image: seeded))
    }

    var body: some View {
        // A reused row keeps its State. Resolve an already decoded cover
        // synchronously when the URL changes, before the new task runs.
        let image = imageState.image(for: url) ?? url.flatMap({ ImageCache.shared.cachedImage(for: $0) })
        ZStack {
            // Without a crossfade the placeholder is fully covered once the
            // cover is present; skip drawing it under every scrolling row.
            if image == nil || animated {
                placeholder()
            }
            if let image {
                Image(platformImage: image)
                    .resizable()
                    .aspectRatio(contentMode: .fill)
                    .transition(animated ? .opacity.animation(.easeIn(duration: 0.22)) : .identity)
            }
        }
        .task(id: url) {
            guard let url else {
                imageState = CachedImageState()
                return
            }
            // Synchronous memory hit first — no actor hop, no placeholder frame.
            let memoryHit = ImageCache.shared.cachedImage(for: url)
            if imageState.url != url || memoryHit != nil {
                imageState = CachedImageState(url: url, image: memoryHit)
            }
            guard memoryHit == nil else { return }
            let cached = await ImageCache.shared.image(for: url) { preview in
                guard !Task.isCancelled else { return }
                imageState.finish(preview, for: url)
            }
            guard !Task.isCancelled, let cached else { return }
            imageState.finish(cached, for: url)
        }
    }
}

extension CachedAsyncImage where Placeholder == AnyView {
    /// Default placeholder: a quiet neutral fill with a music note.
    init(url: URL?, animated: Bool = true) {
        self.init(url: url, animated: animated) {
            AnyView(
                ZStack {
                    Rectangle().fill(.quaternary.opacity(0.5))
                    Image(systemName: "music.note")
                        .font(.system(size: 20, weight: .medium))
                        .foregroundStyle(.quaternary)
                }
            )
        }
    }
}

enum ImageCacheFetchOutcome {
    case success(Data, URLResponse)
    case tooLarge
    case failed
}

/// One capped image download. `session.data(for:)` lands the
/// whole body in memory before any size check can run; this
/// delegate accumulates with a hard cap and cancels the transfer
/// the moment the body exceeds it (or declares it will).
final class CappedImageDownload: NSObject, URLSessionDataDelegate,
    @unchecked Sendable {

    private let limit: Int
    private let lock = NSLock()
    private var body = Data()
    private var response: URLResponse?
    private var tooLarge = false
    private var continuation: CheckedContinuation<ImageCacheFetchOutcome, Never>?
    private var session: URLSession?
    private var dataTask: URLSessionDataTask?
    private var cancelRequested = false

    private init(limit: Int) { self.limit = limit }

    static func fetch(_ request: URLRequest,
                      configuration: URLSessionConfiguration,
                      limit: Int) async -> ImageCacheFetchOutcome {
        let download = CappedImageDownload(limit: limit)
        return await download.run(request, configuration: configuration)
    }

    private func run(_ request: URLRequest,
                     configuration: URLSessionConfiguration)
        async -> ImageCacheFetchOutcome {
        await withTaskCancellationHandler {
            await withCheckedContinuation { continuation in
                lock.lock()
                self.continuation = continuation
                lock.unlock()
                let session = URLSession(configuration: configuration,
                                         delegate: self, delegateQueue: nil)
                let task = session.dataTask(with: request)
                lock.lock()
                self.session = session
                self.dataTask = task
                let cancelled = cancelRequested
                lock.unlock()
                if cancelled { task.cancel() }
                task.resume()
            }
        } onCancel: {
            self.cancel()
        }
    }

    private func cancel() {
        lock.lock()
        cancelRequested = true
        let task = dataTask
        lock.unlock()
        task?.cancel()
    }

    private func finish(_ outcome: ImageCacheFetchOutcome) {
        lock.lock()
        let continuation = self.continuation
        self.continuation = nil
        let session = self.session
        self.session = nil
        self.dataTask = nil
        lock.unlock()
        session?.finishTasksAndInvalidate()
        continuation?.resume(returning: outcome)
    }

    func urlSession(_ session: URLSession, dataTask: URLSessionDataTask,
                    didReceive response: URLResponse,
                    completionHandler: @escaping (URLSession.ResponseDisposition) -> Void) {
        lock.lock()
        self.response = response
        if response.expectedContentLength > Int64(limit) {
            tooLarge = true
        }
        let oversized = tooLarge
        lock.unlock()
        completionHandler(oversized ? .cancel : .allow)
    }

    func urlSession(_ session: URLSession, dataTask: URLSessionDataTask,
                    didReceive data: Data) {
        lock.lock()
        body.append(data)
        if body.count > limit {
            tooLarge = true
            body = Data()
        }
        let oversized = tooLarge
        lock.unlock()
        if oversized { dataTask.cancel() }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask,
                    didCompleteWithError error: Error?) {
        lock.lock()
        let oversized = tooLarge
        let body = self.body
        let response = self.response
        lock.unlock()
        if oversized {
            finish(.tooLarge)
        } else if error == nil, let response {
            finish(.success(body, response))
        } else {
            finish(.failed)
        }
    }
}
