import AVFoundation
import Foundation

struct QueuePrefetchRequest: Equatable {
    let scope: String?
    let currentTrackID: Int
    let tracks: [Track]
    let quality: String
    let pendingDownloadTrackIDs: Set<Int>
    /// Window budget for this request; nil keeps the prefetcher's
    /// own limits. The player sizes it by network (five ahead on
    /// WiFi, three on cellular, the next song alone while the
    /// window is still opening in stages), so a network change
    /// that widens/narrows the window is a new request whose
    /// budget the running worker adopts, not a silent
    /// continuation of the old one.
    let limits: PrefetchLimits?
    /// The transfer may use a metered (cellular) link: the
    /// cellular window's three songs are fetched that way, and
    /// only while the link actually is metered -- a WiFi window
    /// forbids it, so a handover to cellular mid-download does
    /// not silently spend cellular bytes on a five-song window.
    let allowsExpensiveNetwork: Bool

    init(scope: String?, currentTrackID: Int, tracks: [Track], quality: String,
         pendingDownloadTrackIDs: Set<Int>, limits: PrefetchLimits? = nil,
         allowsExpensiveNetwork: Bool = false) {
        self.scope = scope
        self.currentTrackID = currentTrackID
        self.tracks = tracks
        self.quality = quality
        self.pendingDownloadTrackIDs = pendingDownloadTrackIDs
        self.limits = limits
        self.allowsExpensiveNetwork = allowsExpensiveNetwork
    }

    static func == (lhs: Self, rhs: Self) -> Bool {
        lhs.scope == rhs.scope && lhs.currentTrackID == rhs.currentTrackID && lhs.tracks == rhs.tracks
            && lhs.quality == rhs.quality && lhs.limits == rhs.limits
            && lhs.allowsExpensiveNetwork == rhs.allowsExpensiveNetwork
    }
}

/// Where one upcoming song can be fetched from, as the song URL API answers.
struct QueuePrefetchSource {
    let url: URL
    let servedQuality: String?
    /// Zero when the server did not say.
    let byteCount: Int64
    let fileExtension: String?
    /// Which source the bytes came from, for the cache record: a
    /// server-resolved stream is stored as `.unblock("自定义音源")`, so a
    /// cache hit restores the unblock routing instead of looking like an
    /// official file. Defaults to `.netease`, the previous behaviour.
    let source: AudioCacheSource

    /// Explicit initializer: the memberwise one is not relied on, so a
    /// caller can always pass `source` (the build proved the synthesized
    /// one does not accept it). The default lives on the parameter, not
    /// on the property: a `let` with an inline default may not be
    /// assigned again inside `init`.
    init(url: URL, servedQuality: String?, byteCount: Int64, fileExtension: String?, source: AudioCacheSource = .netease) {
        self.url = url
        self.servedQuality = servedQuality
        self.byteCount = byteCount
        self.fileExtension = fileExtension
        self.source = source
    }
}

/// Fills the song cache with the next few songs while the network is free, so
/// the queue keeps playing when it is not. One bounded worker; every await is
/// followed by a generation check so a late answer cannot start work for a
/// replaced queue or account.
@MainActor
final class QueuePrefetcher {
    typealias Resolver = (Track, String) async throws -> QueuePrefetchSource?
    /// The byte cap is the window budget left for this song: the
    /// transfer aborts at it instead of downloading in full first.
    typealias Downloader = (URLRequest, Int64) async throws -> (URL, URLResponse)
    private let cache: AudioCache
    private let resolver: Resolver
    private let download: Downloader
    private let cacheLimitMB: () async -> Int
    private let isDownloaded: @MainActor (Int) -> Bool
    private let completion: (Track, String?) async -> Void
    private let limits: PrefetchLimits
    private var request: QueuePrefetchRequest?
    private var generation = 0
    private var worker: Task<Void, Never>?
    private var pendingDownloadTrackIDs: Set<Int> = []
    private var windowBytes: Int64 = 0
    /// Per-song share of `windowBytes`, so a rolling window can
    /// drop the song that just started playing (and its bytes)
    /// from the budget instead of charging the replenished tail
    /// song against bytes already spent on songs now behind.
    private var windowTrackBytes: [Int: Int64] = [:]
    /// The song the worker is resolving/downloading right now,
    /// and the ticket that owns it: a continuation update keeps
    /// the worker only while this song is still in the window.
    private var inFlightTrackID: Int?
    private var inFlightTicket: Int?
    private var visitedTrackIDs: Set<Int> = []
    /// Tracks whose window outcome is final (stored, cached,
    /// downloaded, unavailable, over the entry ceiling). A suspend
    /// rewinds `visitedTrackIDs` to this set, so the song whose
    /// transfer was interrupted is retried on resume while settled
    /// songs are not resolved or downloaded again.
    private var settledTrackIDs: Set<Int> = []
    /// The window is held because the playing stream is buffering
    /// or resolving: its transfers must yield the whole link to
    /// the song the listener is actually hearing.
    private var suspended = false
    private var retriedTrackIDs: Set<Int> = []
    private let retryDelay: Duration
    private var windowStopped = false
    private(set) var completedTrackIDs: [Int] = []

    init(cache: AudioCache = .shared, limits: PrefetchLimits = .playback,
         cacheLimitMB: @escaping () async -> Int = { await SettingsManager.shared.effectiveAudioCacheSizeMB() },
         isDownloaded: @escaping @MainActor (Int) -> Bool = { DownloadManager.shared.isDownloaded(trackID: $0) },
         resolver: @escaping Resolver = QueuePrefetcher.resolveSongURL,
         download: @escaping Downloader = QueuePrefetcher.boundedDownload,
         completion: @escaping (Track, String?) async -> Void = QueuePrefetcher.keepPlaybackData,
         retryDelay: Duration = .seconds(10)) {
        self.cache = cache
        self.limits = limits
        self.cacheLimitMB = cacheLimitMB
        self.isDownloaded = isDownloaded
        self.resolver = resolver
        self.download = download
        self.completion = completion
        self.retryDelay = retryDelay
    }

    /// Only a free, unmetered network and a device not saving power fill the
    /// cache ahead of time.
    nonisolated static func permits(network: DownloadNetworkState, lowPower: Bool) -> Bool {
        network.connected && !network.expensive && !network.constrained && !lowPower
    }

    /// A metered network may fill its (narrower, three-song)
    /// window: gating the whole fill on an unmetered link meant
    /// cellular listening got only the server warm-up -- a fast
    /// resolve, then the switch still buffered the stream from
    /// the CDN, so the prefetch felt like it did nothing. Low
    /// Data Mode (`constrained`) and Low Power still fill
    /// nothing, on any network.
    nonisolated static func permitsMetered(network: DownloadNetworkState, lowPower: Bool) -> Bool {
        network.connected && !network.constrained && !lowPower
    }

    func update(_ next: QueuePrefetchRequest?) {
        // Pending explicit downloads are handled by the background session.
        let pending = next?.pendingDownloadTrackIDs ?? []
        let pendingChanged = pending != pendingDownloadTrackIDs
        pendingDownloadTrackIDs = pending
        if next == request {
            // An active worker rechecks eligibility after its current song.
            // An idle window resumes with its original byte/track accounting:
            // after a pending download leaves, and after a buffering
            // suspend once the playing stream sounds again.
            if (pendingChanged || suspended), let next, worker == nil, !windowStopped {
                suspended = false
                startWorker(next)
            }
            return
        }
        // A continuation of the same window must not cancel and
        // restart the transfer already under way: cancelling
        // discarded the partial download and started it over
        // exactly when a skip was most likely, and on cellular
        // the re-download spends the same bytes twice.
        // Continuations are the staged opening widening (next
        // song alone a few seconds in, the full window at 10s),
        // a network change widening or narrowing the window
        // (cellular three <-> WiFi five), and the rolling
        // advance: a song starts playing, the window shifts by
        // one and admits one more at the tail. Keep the
        // visited/settled/byte accounting for the songs still
        // in the window, swap the request, and let the running
        // worker adopt the new budget/membership at its next
        // song; its completion restarts on the new request to
        // fill whatever was appended. A continuation that
        // arrives after the worker finished (or stopped on the
        // old budget) starts it again here. An update carrying
        // a request is the player's "sound is back" signal (it
        // suspends instead while buffering), so a continuation
        // that lands on a suspended window resumes it too,
        // exactly as a replacement request would.
        //
        // The worker is kept only while the song it is fetching
        // is still in the new window and the transfer may use
        // the new link: a rollover whose in-flight song just
        // started playing (or was skipped past) must not keep
        // downloading it beside its own stream, and a transfer
        // created on WiFi forbids expensive access, so keeping
        // it after a handover to cellular would stall it
        // against the link instead of filling the cellular
        // window. Either way the accounting survives and the
        // interrupted song -- if still in the window -- is
        // retried by the restarted worker; only its partial
        // transfer is lost (the bounded download has no resume).
        if let next, let old = request, isContinuation(from: old, to: next) {
            let newIDs = Set(next.tracks.map(\.id))
            let keepWorker = worker != nil
                && (inFlightTrackID.map { newIDs.contains($0) } ?? true)
                && !(next.allowsExpensiveNetwork && !old.allowsExpensiveNetwork)
            request = next
            visitedTrackIDs.formIntersection(newIDs)
            settledTrackIDs.formIntersection(newIDs)
            retriedTrackIDs.formIntersection(newIDs)
            completedTrackIDs.removeAll { !newIDs.contains($0) }
            windowTrackBytes = windowTrackBytes.filter { newIDs.contains($0.key) }
            windowBytes = windowTrackBytes.values.reduce(0, +)
            windowStopped = false
            suspended = false
            if !keepWorker {
                if worker != nil {
                    generation += 1
                    worker?.cancel()
                    worker = nil
                    inFlightTrackID = nil
                    inFlightTicket = nil
                    visitedTrackIDs = settledTrackIDs
                }
                startWorker(next)
            }
            return
        }
        cancel()
        request = next
        completedTrackIDs = []
        windowBytes = 0
        windowTrackBytes = [:]
        settledTrackIDs = []
        retriedTrackIDs = []
        // Not seeded with the current id: when the next occurrence
        // is the same song (repeat / duplicate), it still needs its
        // cache fill; downloaded/cached copies skip free in run().
        visitedTrackIDs = []
        windowStopped = false
        guard let next else { return }
        startWorker(next)
    }

    func cancel() {
        generation += 1
        request = nil
        suspended = false
        worker?.cancel()
        worker = nil
        inFlightTrackID = nil
        inFlightTicket = nil
    }

    /// Holds the window while the current song buffers or resolves.
    /// The fill used to keep downloading through a stall -- the
    /// upcoming lossless files competing with the stream that
    /// was already starving, at a task priority that is only a
    /// scheduling hint and throttles nothing. The request and its
    /// byte/track accounting survive; the interrupted song is
    /// un-visited so the resume retries it instead of skipping it
    /// for the rest of the window. `update` with the same request
    /// (the buffering publisher re-runs it when sound returns)
    /// resumes the worker.
    func suspend() {
        guard request != nil, !suspended else { return }
        suspended = true
        generation += 1
        worker?.cancel()
        worker = nil
        inFlightTrackID = nil
        inFlightTicket = nil
        visitedTrackIDs = settledTrackIDs
    }

    /// The window currently filling, so the player can tell a
    /// still-valid paused window from a stale one.
    var currentRequest: QueuePrefetchRequest? { request }

    /// The same window, continued: same scope and quality, and
    /// either the same current song with one track list a
    /// prefix of the other (staged widening, network widening
    /// or narrowing, a trimmed queue), or a rolling advance --
    /// the new current song sat in the old window and the
    /// overlap is the old window's tail at the new window's
    /// head, with one song appended per song played/skipped.
    /// Anything else (a different queue, a quality or account
    /// change, a reshuffled order) replaces the window.
    private func isContinuation(from old: QueuePrefetchRequest, to new: QueuePrefetchRequest) -> Bool {
        guard old.scope == new.scope, old.quality == new.quality else { return false }
        let oldIDs = old.tracks.map(\.id), newIDs = new.tracks.map(\.id)
        if old.currentTrackID == new.currentTrackID {
            let shared = min(oldIDs.count, newIDs.count)
            return Array(oldIDs.prefix(shared)) == Array(newIDs.prefix(shared))
        }
        guard let advanced = oldIDs.firstIndex(of: new.currentTrackID) else { return false }
        let overlap = Array(oldIDs.dropFirst(advanced + 1))
        return overlap == Array(newIDs.prefix(overlap.count))
    }

    private func startWorker(_ request: QueuePrefetchRequest) {
        let ticket = generation
        worker = Task { [weak self] in
            guard let self, self.isCurrent(ticket) else { return }
            await self.run(request, ticket: ticket)
            guard self.isCurrent(ticket) else { return }
            self.worker = nil
            // The window widened while this worker ran its
            // captured tracks (or stopped on the narrower
            // budget): continue on the widened request with the
            // accounting intact instead of leaving the added
            // songs unfilled for the rest of the song.
            if let current = self.request, current != request, !self.suspended {
                self.windowStopped = false
                self.startWorker(current)
            }
        }
    }

    private func isCurrent(_ ticket: Int) -> Bool { ticket == generation && !Task.isCancelled }

    private func run(_ request: QueuePrefetchRequest, ticket: Int) async {
        let limits = request.limits ?? self.limits
        let tracks = limits.window(request.tracks)
        // Resolve the whole window's addresses concurrently, but
        // pipeline the downloads behind them: the fill loop awaits
        // only the resolve of the song it is about to download, so
        // the next song starts transferring as soon as *its*
        // address lands. Collecting every resolve first (the old
        // shape) held the next song's download hostage to the
        // slowest resolve in the window -- a cold third track
        // delayed a cache-hit next track by seconds. Downloads
        // stay serial in queue order -- parallel transfers would
        // split bandwidth and land the *next* song later, which is
        // the one that matters most.
        let resolveTasks = await preResolve(tracks, request: request, ticket: ticket)
        guard isCurrent(ticket) else {
            resolveTasks.values.forEach { $0.cancel() }
            return
        }
        // Cancellation propagates to every resolve still running:
        // a replaced window's resolves must not run to completion
        // and compete with the new window's.
        await withTaskCancellationHandler {
            await fill(tracks, request: request, limits: limits, ticket: ticket, resolveTasks: resolveTasks)
        } onCancel: {
            resolveTasks.values.forEach { $0.cancel() }
        }
    }

    /// The budget a running worker should obey now: a
    /// continuation update may have swapped the request (and
    /// its limits) under it since it captured its own.
    private func effectiveLimits(captured: PrefetchLimits) -> PrefetchLimits {
        request?.limits ?? captured
    }

    /// Whether a song from a worker's captured window is still
    /// in the current window after a continuation swap.
    private func stillInWindow(_ id: Int, captured: QueuePrefetchRequest) -> Bool {
        guard let current = request, current != captured else { return true }
        return current.tracks.contains { $0.id == id }
    }

    private func fill(_ tracks: [Track], request: QueuePrefetchRequest, limits capturedLimits: PrefetchLimits, ticket: Int,
                      resolveTasks: [Int: Task<QueuePrefetchSource?, Error>]) async {
        var prefetched = resolveTasks
        // Resolves for songs the window never reaches (budget stop,
        // second failure) are cancelled instead of finishing into
        // the void; cancelling a completed task is a no-op.
        defer { prefetched.values.forEach { $0.cancel() } }
        // Tracks cooling down before their one retry. The retry
        // used to sleep in place at the head of the window, so
        // one transient failure stalled every later track's
        // fill for the whole delay; now later tracks fill first
        // and the retry runs when its delay expires.
        var retryNotBefore: [Int: Date] = [:]
        // The first song actually transferred is the one a skip
        // lands on soonest; it gets the fast lane in store().
        var downloadedAny = false
        // A continuation update swaps `self.request` under the
        // running worker (staged widening, network widening or
        // narrowing, rolling advance). The worker adopts the new
        // budget and membership at each song instead of finishing
        // its captured window: after a WiFi->cellular narrowing
        // it must not keep downloading the fourth and fifth
        // songs on cellular, and after a rollover it must not
        // fetch songs already played past. Appended songs are
        // filled by the completion restart on the new request.
        while true {
            let now = Date()
            guard let track = tracks.first(where: {
                stillInWindow($0.id, captured: request)
                    && !visitedTrackIDs.contains($0.id)
                    && !pendingDownloadTrackIDs.contains($0.id)
                    && (retryNotBefore[$0.id].map { $0 <= now } ?? true)
            }) else {
                let cooling = tracks.compactMap { candidate -> Date? in
                    guard stillInWindow(candidate.id, captured: request),
                          !visitedTrackIDs.contains(candidate.id),
                          !pendingDownloadTrackIDs.contains(candidate.id),
                          let until = retryNotBefore[candidate.id],
                          until > now else { return nil }
                    return until
                }
                guard let earliest = cooling.min() else { break }
                try? await Task.sleep(
                    for: .seconds(max(0, earliest.timeIntervalSinceNow)))
                guard isCurrent(ticket) else { return }
                continue
            }
            guard isCurrent(ticket) else { return }
            inFlightTrackID = track.id
            inFlightTicket = ticket
            defer {
                if inFlightTicket == ticket { inFlightTrackID = nil; inFlightTicket = nil }
            }
            visitedTrackIDs.insert(track.id)
            // Settled unless the iteration is cut short (suspend /
            // replaced window: ticket no longer current) or it is
            // the one-retry path below, which re-queues the track.
            var settled = true
            defer {
                if settled, isCurrent(ticket) { settledTrackIDs.insert(track.id) }
            }
            if isDownloaded(track.id) { continue }
            do {
                if try await cache.entry(for: track.id, requestedQuality: request.quality) != nil {
                    guard isCurrent(ticket) else { return }
                    // Already on the phone: it must not consume the
                    // window's byte budget or stop the window --
                    // charging it here left later, uncached tracks
                    // unprefetched behind a song that needed no
                    // transfer at all (downloaded tracks already
                    // skip free above).
                    continue
                }
                guard isCurrent(ticket) else { return }
                let source: QueuePrefetchSource?
                if let early = prefetched.removeValue(forKey: track.id) {
                    // Await only this song's resolve; later songs
                    // keep resolving behind its download. A failed
                    // resolve is consumed here, so the one-retry
                    // path below re-resolves inline exactly as a
                    // serial resolve would.
                    source = try await early.value
                } else {
                    source = try await resolver(track, request.quality)
                }
                guard let source else { continue }
                guard isCurrent(ticket) else { return }
                // The window may have narrowed or rolled while
                // this song resolved; do not spend bytes on a
                // song it no longer contains.
                guard stillInWindow(track.id, captured: request) else { continue }
                let limits = effectiveLimits(captured: capturedLimits)
                guard !pendingDownloadTrackIDs.contains(track.id) else {
                    settled = false
                    visitedTrackIDs.remove(track.id)
                    continue
                }
                let limitMB = await cacheLimitMB()
                guard isCurrent(ticket) else { return }
                // A song the cache could never hold is skipped; one the window
                // has no room for ends the window.
                // byteCount is 0 when the server did not say (the
                // usual case): the budget check must not pass on
                // that and only discover the real size after a full
                // download. Unknown sizes are bounded by the cap
                // handed to the transfer below.
                if source.byteCount > 0 {
                    guard CachingAudioResourceLoader.canCache(contentLength: source.byteCount, maximumSizeMB: limitMB) else { continue }
                    guard source.byteCount <= limits.bytes - windowBytes else { windowStopped = true; return }
                }
                let remainingBytes = limits.bytes - windowBytes
                guard remainingBytes > 0 else { windowStopped = true; return }
                let stored = try await store(source, track: track, quality: request.quality,
                                             limitMB: limitMB, maximumEntryBytes: remainingBytes, ticket: ticket,
                                             allowsExpensiveNetwork: self.request?.allowsExpensiveNetwork
                                                 ?? request.allowsExpensiveNetwork,
                                             isNextTrack: !downloadedAny)
                guard isCurrent(ticket) else { return }
                guard let stored else { continue }
                windowBytes += stored
                windowTrackBytes[track.id] = stored
                downloadedAny = true
                await completion(track, request.scope)
                if isCurrent(ticket) { completedTrackIDs.append(track.id) }
            } catch {
                guard isCurrent(ticket) else { return }
                // Over the transfer cap is deterministic, not network
                // trouble: retrying re-downloads up to the same cap
                // after a delay and then stops the window. Which cap
                // bound decides: a song over the cache's per-entry
                // ceiling is skipped so smaller songs behind it still
                // fill; a song over the remaining window budget ends
                // the window, exactly like a known byteCount over it.
                if (error as? URLError)?.code == .dataLengthExceedsMaximum {
                    if effectiveLimits(captured: capturedLimits).bytes - windowBytes
                        > AudioCache.automaticPlaybackEntryMaximumBytes {
                        continue
                    }
                    windowStopped = true
                    return
                }
                // One delayed retry per track on network trouble:
                // a transient URLError used to stop the whole
                // window for the rest of the current song, with
                // nothing re-triggering it (update() with the same
                // request is a no-op once stopped). A second
                // failure ends the window; an unavailable song
                // only consumes its slot.
                // Deterministic answers (empty body, non-2xx) will
                // not change on a retry: consume the slot and let
                // later songs fill instead of stopping the window.
                if let urlError = error as? URLError,
                   urlError.code == .zeroByteResource
                    || urlError.code == .badServerResponse {
                    continue
                }
                if error is URLError {
                    guard !retriedTrackIDs.contains(track.id) else {
                        windowStopped = true
                        return
                    }
                    retriedTrackIDs.insert(track.id)
                    settled = false
                    visitedTrackIDs.remove(track.id)
                    let delay = retryDelay.components
                    retryNotBefore[track.id] = Date().addingTimeInterval(
                        Double(delay.seconds)
                            + Double(delay.attoseconds) / 1e18)
                }
            }
        }
    }

    /// Starts concurrent address resolution for every window track
    /// that is not already downloaded, pending, visited or cached,
    /// returning the in-flight tasks for the fill loop to await one
    /// by one. Cached and downloaded tracks are marked visited here
    /// (free, no budget), mirroring the serial loop's accounting.
    private func preResolve(
        _ tracks: [Track], request: QueuePrefetchRequest, ticket: Int
    ) async -> [Int: Task<QueuePrefetchSource?, Error>] {
        var candidates: [Track] = []
        for track in tracks
        where !visitedTrackIDs.contains(track.id)
            && !pendingDownloadTrackIDs.contains(track.id) {
            guard isCurrent(ticket) else { return [:] }
            if isDownloaded(track.id) {
                visitedTrackIDs.insert(track.id)
                continue
            }
            if (try? await cache.entry(for: track.id, requestedQuality: request.quality)) != nil {
                // A suspend during the await rewound visited to the
                // settled set; inserting now (stale ticket) marked
                // the song visited for the resumed window, which
                // then skipped it for the rest of the song.
                if isCurrent(ticket) { visitedTrackIDs.insert(track.id) }
                continue
            }
            candidates.append(track)
        }
        guard candidates.count > 1 else {
            // Single candidate: the serial loop resolves it inline,
            // preserving the one-retry accounting exactly.
            return [:]
        }
        let resolver = self.resolver
        let quality = request.quality
        // The same song can occupy two window slots; one resolve
        // serves both (the second slot finds it cached or visited).
        var seen: Set<Int> = []
        return Dictionary(uniqueKeysWithValues: candidates
            .filter { seen.insert($0.id).inserted }
            .map { track in
                (track.id, Task { try await resolver(track, quality) })
            })
    }

    /// Downloads one song into the cache. Returns its byte count, or nil when
    /// the cache would not keep it: too large for the limit, cleared meanwhile,
    /// or of a type it cannot name.
    private func store(_ source: QueuePrefetchSource, track: Track, quality: String, limitMB: Int,
                       maximumEntryBytes: Int64, ticket: Int,
                       allowsExpensiveNetwork: Bool = false,
                       isNextTrack: Bool = false) async throws -> Int64? {
        var urlRequest = URLRequest(url: source.url)
        // Idle timeout: the single worker used to hang forever on
        // a stalled CDN (URLSession's default resource timeout is
        // days), so the rest of the window never prefetched.
        urlRequest.timeoutInterval = 30
        // Background service type for every fill download, the
        // next song included, not just low task priority:
        // priority only orders tasks inside one session and
        // throttles nothing. The next song briefly transferred
        // at the default service type so it would land before a
        // skip; on device that put a lossless download head-to-
        // head with the playing stream's avStreaming traffic
        // seconds into the song, and the stream starved --
        // played two seconds, stalled, played. Smooth current
        // playback outranks a faster fill: the system yields
        // background transfers to the stream, the window opens
        // 10s in with minutes of song left to land in, and the
        // buffering suspend still yields the whole link
        // whenever the stream starves anyway.
        _ = isNextTrack
        urlRequest.networkServiceType = .background
        urlRequest.allowsExpensiveNetworkAccess = allowsExpensiveNetwork
        urlRequest.allowsConstrainedNetworkAccess = false
        // Cap the transfer at this song's remaining window budget
        // (and the cache's per-entry ceiling): an unknown-size song
        // used to download in full under the 64MB entry cap and
        // only then be discarded for busting the window budget.
        let cap = min(maximumEntryBytes, AudioCache.automaticPlaybackEntryMaximumBytes)
        let (temporary, response) = try await download(urlRequest, cap)
        let fileManager = FileManager.default
        // The downloaded file, renamed below once its real type
        // is known; cleanup follows the rename.
        var downloaded = temporary
        var kept = false
        defer { if !kept { try? fileManager.removeItem(at: downloaded) } }
        guard isCurrent(ticket) else { return nil }
        let http = response as? HTTPURLResponse
        guard let http, (200..<300).contains(http.statusCode) else { throw URLError(.badServerResponse) }
        // Declared length over the entry budget: never commit it
        // (the bounded downloader already aborts mid-transfer).
        if http.expectedContentLength > maximumEntryBytes { return nil }
        let byteCount = Int64((try? temporary.resourceValues(forKeys: [.fileSizeKey]).fileSize) ?? 0)
        guard byteCount > 0 else { throw URLError(.zeroByteResource) }
        // A cleanly closed but truncated body (proxy cut, dropped
        // write) otherwise committed as the complete song: the
        // metadata byte count was measured from the truncated
        // file itself, so no later size check could tell.
        if http.expectedContentLength > 0, byteCount != http.expectedContentLength {
            throw URLError(.networkConnectionLost)
        }
        guard byteCount <= maximumEntryBytes,
              CachingAudioResourceLoader.canCache(contentLength: byteCount, maximumSizeMB: limitMB) else { return nil }
        // Name the file by its real type BEFORE probing it. The
        // transfer lands as `prefetch-<uuid>.part`, and
        // AVURLAsset picks its parser from the extension: on a
        // `.part` file the duration load fails / is indefinite,
        // so the probe below read every real song (>30s) as
        // unmeasured and discarded the download it had just
        // finished -- the cache fill ran, spent the bytes, and
        // kept nothing, leaving only the server warm-up. (The
        // tests never saw it: their tracks are 3s, under the
        // probe gate.) An extension the URL/content type cannot
        // name (extensionless signed URL, octet-stream) is
        // sniffed from the file's own header instead of
        // discarding a complete song for want of a name.
        let contentType = http.mimeType ?? http.value(forHTTPHeaderField: "Content-Type")
        var fileExtension = source.fileExtension.flatMap({ Self.sanitized($0) })
            ?? CachingAudioResourceLoader.fileExtension(for: source.url, contentType: contentType)
        if fileExtension == nil
            || CachingAudioResourceLoader.resourceContentType(for: fileExtension!) == nil {
            fileExtension = Self.sniffedFileExtension(of: temporary) ?? fileExtension
        }
        guard let fileExtension else { return nil }
        if temporary.pathExtension.lowercased() != fileExtension {
            let named = temporary.deletingPathExtension()
                .appendingPathExtension(fileExtension)
            do {
                try fileManager.moveItem(at: temporary, to: named)
                downloaded = named
            } catch {
                return nil
            }
        }
        // Duration probe: a spoken notice must not enter the cache
        // as the song (playback would reject and evict it, but the
        // window budget was spent fetching it).
        if track.duration > 30 {
            let seconds = (try? await AVURLAsset(url: downloaded).load(.duration).seconds) ?? -1
            guard isCurrent(ticket) else { return nil }
            // A spoken notice is a few seconds whatever the song's
            // length; the old >60s gate cached notices as short
            // songs. NaN/inf durations are not a measured song.
            // A failed/indefinite duration probe (-1 sentinel,
            // NaN, infinity) is not a measured song: committing
            // it cached corrupt/non-audio bodies the probe was
            // meant to keep out.
            guard seconds.isFinite, seconds >= 0 else { return nil }
            if seconds < min(15, track.duration / 2) { return nil }
        }
        let session = try await cache.beginWrite(trackID: track.id, requestedQuality: quality, servedQuality: source.servedQuality,
                                                 source: source.source, fileExtension: fileExtension,
                                                 maximumSizeMB: limitMB, maximumEntryBytes: maximumEntryBytes)
        do {
            // Same-volume move, but still file IO on the main actor.
            let partial = session.partialFileURL
            let fileToMove = downloaded
            try await Task.detached(priority: .utility) {
                try FileManager.default.removeItem(at: partial)
                try FileManager.default.moveItem(at: fileToMove, to: partial)
            }.value
            kept = true
        } catch {
            try? await cache.discard(session)
            throw error
        }
        let commit: AudioCacheCommitResult
        do {
            commit = try await cache.commitAndRetain(session, byteCount: byteCount, contentType: contentType)
        } catch {
            // A throw after the move (metadata write, previous-entry
            // removal) left the partial/final file behind with the
            // session already forgotten by the cache, so discard
            // alone could not reach it; remove what is still there.
            try? await cache.discard(session)
            try? FileManager.default.removeItem(at: session.partialFileURL)
            throw error
        }
        switch commit {
        case .retained(_, let lease):
            try? await cache.release(lease)
            return byteCount
        case .deferredDiscard, .rejectedForCurrentLimit:
            try? await cache.discard(session)
            return nil
        }
    }

    /// The audio type a downloaded file's own header declares,
    /// for addresses that carry no usable extension and a
    /// generic content type. Only formats the cache can name
    /// and the deck can play.
    nonisolated static func sniffedFileExtension(of url: URL) -> String? {
        guard let handle = try? FileHandle(forReadingFrom: url) else { return nil }
        defer { try? handle.close() }
        guard let head = try? handle.read(upToCount: 16), head.count >= 4 else { return nil }
        let bytes = [UInt8](head)
        func ascii(_ range: Range<Int>) -> String {
            String(bytes: bytes[range], encoding: .ascii) ?? ""
        }
        if ascii(0..<4) == "fLaC" { return "flac" }
        if ascii(0..<3) == "ID3" { return "mp3" }
        if ascii(0..<4) == "OggS" { return "ogg" }
        if bytes.count >= 12, ascii(0..<4) == "RIFF", ascii(8..<12) == "WAVE" { return "wav" }
        if bytes.count >= 8, ascii(4..<8) == "ftyp" { return "m4a" }
        // MPEG audio frame sync without an ID3 tag.
        if bytes[0] == 0xFF, bytes[1] & 0xE0 == 0xE0, bytes[1] & 0x06 != 0 { return "mp3" }
        return nil
    }

    /// Default transfer with a hard byte cap: aborts as soon as the
    /// declared Content-Length or the received bytes exceed the
    /// largest entry the cache would ever keep, instead of pulling
    /// an unbounded body to disk and rejecting it afterwards.
    static func boundedDownload(_ request: URLRequest, cap: Int64) async throws -> (URL, URLResponse) {
        let box = BoundedDownloadBox()
        return try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { continuation in
                let delegate = BoundedDownloadDelegate(cap: cap, continuation: continuation)
                let session = URLSession(configuration: .ephemeral, delegate: delegate, delegateQueue: nil)
                delegate.session = session
                box.delegate = delegate
                // Cancelled before the delegate existed: the session
                // is already invalidated, so creating/resuming a task
                // on it must not happen.
                if box.cancelled {
                    delegate.cancelTransfer()
                    return
                }
                let task = session.dataTask(with: request)
                // The window now opens early in the current song;
                // the fill yields bandwidth scheduling to the
                // playing stream instead of competing at equal
                // priority.
                task.priority = URLSessionTask.lowPriority
                // Cancellation may have landed between the check
                // above and here, invalidating the session under a
                // task about to resume; begin() decides atomically.
                box.begin(task)
            }
        } onCancel: {
            box.cancel()
        }
    }

    private static func sanitized(_ fileExtension: String) -> String? {
        let value = fileExtension.lowercased()
        guard !value.isEmpty, value.count <= 10, value.unicodeScalars.allSatisfy(CharacterSet.alphanumerics.contains) else { return nil }
        return CachingAudioResourceLoader.resourceContentType(for: value) == nil ? nil : value
    }

    /// Resolve every cache-fill download on the imun server at the
    /// requested (preferred) quality. Unlike the next-track
    /// warm-up, which only needs the server's cache warm and goes
    /// through `prefetchOnServer`, this path needs the actual
    /// address to download bytes into the song cache, so it
    /// resolves. Its failures record no toast reason and feed no
    /// failure memory, so they cannot block the eventual tap.
    /// Platform APIs only provide the catalog track and playlist
    /// metadata.
    static func resolveSongURL(track: Track, quality: String) async throws -> QueuePrefetchSource? {
        let wanted = AudioQuality(rawValue: quality) ?? .exhigh
        let resolution = await UnblockResolver.resolveMusicSource(
            track, quality: wanted, purpose: .prefetch)
        guard let stream = resolution.source else { return nil }
        return .init(
            url: stream.url,
            servedQuality: stream.quality?.rawValue,
            byteCount: 0,
            fileExtension: nil,
            source: .unblock(stream.id.displayName))
    }

    /// Track metadata and artwork a cached song shows offline, like
    /// a download. Nothing here may delay the next window download:
    /// the record is a local write, but the artwork fetch and the
    /// lyrics resolve are network round trips, so both run in the
    /// background (the artwork fetch used to be awaited in the
    /// serial fill loop, between one song landing and the next
    /// song's transfer starting).
    static func keepPlaybackData(track: Track, scope: String?) async {
        guard let scope else { return }
        await OfflineMetadataStore.shared.keepPlaybackDataInBackground(track: track, scope: scope)
        Task.detached(priority: .utility) {
            // Lyrics too: an automatic resolve races six providers,
            // but a prefetched song that lands offline should show
            // its words, not only its cover.
            let source = await MainActor.run { LyricsSource.saved(for: track) }
            let existingRequested = await OfflineMetadataStore.shared
                .lyrics(trackID: track.id, scope: scope)?.requestedSource
            if existingRequested == source {
                return
            }
            guard let selection = try? await AlternativeLyricsAPI.resolve(track: track, source: source)
            else { return }
            // The resolve is slow and detached: by the time it
            // lands the account may have switched (writing into the
            // old account's scope) or the listener may have picked
            // a different lyrics source for this song. Either way
            // this answer is stale and must not be stored.
            let stillCurrent = await MainActor.run {
                AccountStore.shared.offlineScope == scope
                    && LyricsSource.saved(for: track) == source
            }
            guard stillCurrent else { return }
            // And a manual switch that already saved its words
            // during the resolve wins over this background copy.
            try? await OfflineMetadataStore.shared.saveLyricsIfUnchanged(
                .init(requestedSource: source, resolvedSource: selection.source,
                      response: selection.response),
                trackID: track.id, scope: scope,
                replacingRequestedSource: existingRequested)
        }
    }
}

/// Streams a prefetch body to a temp file, cancelling the moment it
/// provably exceeds the cap. One-shot: the continuation resumes once.
private final class BoundedDownloadDelegate: NSObject, URLSessionDataDelegate, @unchecked Sendable {
    private let cap: Int64
    private var continuation: CheckedContinuation<(URL, URLResponse), Error>?
    private var received: Int64 = 0
    private var handle: FileHandle?
    private var response: URLResponse?
    private let fileURL = FileManager.default.temporaryDirectory
        .appendingPathComponent("prefetch-\(UUID().uuidString).part")
    var session: URLSession?
    private let lock = NSLock()

    init(cap: Int64, continuation: CheckedContinuation<(URL, URLResponse), Error>) {
        self.cap = cap
        self.continuation = continuation
        super.init()
        FileManager.default.createFile(atPath: fileURL.path, contents: nil)
        handle = try? FileHandle(forWritingTo: fileURL)
    }

    func cancelTransfer() {
        session?.invalidateAndCancel()
        finish(.failure(CancellationError()))
    }

    private func finish(_ result: Result<(URL, URLResponse), Error>) {
        // The close runs under the same lock as the writes below:
        // cancelTransfer finishes from the caller's thread while a
        // data callback may be mid-write on the delegate queue, and
        // closing the handle under that write raced it.
        lock.lock()
        guard let continuation else { lock.unlock(); return }
        self.continuation = nil
        try? handle?.close()
        handle = nil
        lock.unlock()
        session?.invalidateAndCancel()
        session = nil
        if case .failure = result { try? FileManager.default.removeItem(at: fileURL) }
        continuation.resume(with: result)
    }

    func urlSession(_ session: URLSession, dataTask: URLSessionDataTask,
                    didReceive response: URLResponse,
                    completionHandler: @escaping (URLSession.ResponseDisposition) -> Void) {
        self.response = response
        if response.expectedContentLength > cap {
            completionHandler(.cancel)
            finish(.failure(URLError(.dataLengthExceedsMaximum)))
            return
        }
        completionHandler(.allow)
    }

    func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive data: Data) {
        received += Int64(data.count)
        guard received <= cap else {
            dataTask.cancel()
            finish(.failure(URLError(.dataLengthExceedsMaximum)))
            return
        }
        // A failed write (disk full, missing handle) used to be
        // swallowed, leaving a truncated file that committed as
        // the complete song. The write holds the lock `finish`
        // closes under; the failure finish runs after unlocking.
        var writeError: Error?
        lock.lock()
        do {
            guard let handle else { throw URLError(.cannotWriteToFile) }
            try handle.write(contentsOf: data)
        } catch {
            writeError = error
        }
        lock.unlock()
        if let writeError {
            dataTask.cancel()
            finish(.failure(writeError))
        }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        if let error {
            finish(.failure(error))
        } else if let response {
            finish(.success((fileURL, response)))
        } else {
            finish(.failure(URLError(.badServerResponse)))
        }
    }
}

private final class BoundedDownloadBox: @unchecked Sendable {
    private let lock = NSLock()
    private var _delegate: BoundedDownloadDelegate?
    private var _cancelled = false
    var delegate: BoundedDownloadDelegate? {
        get { lock.lock(); defer { lock.unlock() }; return _delegate }
        set { lock.lock(); _delegate = newValue; lock.unlock() }
    }
    var cancelled: Bool { lock.lock(); defer { lock.unlock() }; return _cancelled }
    func cancel() {
        lock.lock(); _cancelled = true; let delegate = _delegate; lock.unlock()
        delegate?.cancelTransfer()
    }
    /// Resumes `task` unless cancellation already won the race.
    func begin(_ task: URLSessionDataTask) {
        // Hold the lock across resume: cancel() sets its flag under
        // the same lock, so it either wins before the resume (and
        // the task is cancelled unstarted) or runs after it (and
        // cancelTransfer cancels a live task) -- never between.
        lock.lock()
        if _cancelled {
            lock.unlock()
            task.cancel()
        } else {
            task.resume()
            lock.unlock()
        }
    }
}
