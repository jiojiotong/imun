import Foundation

/// The strict verdict of a single address liveness probe. Ported from
/// Coda's health check so the two apps report the same verdicts: a
/// non-empty address is not enough, it must answer 2xx, be audio iOS can
/// play, and not be a preview/placeholder file.
enum URLProbeOutcome: Sendable {
    case playable(byteCount: Double?, contentType: String?)
    /// A non-2xx HTTP status (410, 404, 502, 522, …).
    case deadHTTP(status: Int)
    /// No response within the probe timeout.
    case timeout
    /// Any other URLSession error, as its localized description.
    case network(String)
    /// The address is audio iOS cannot play (.ogg, .opus, video, …).
    /// Carries the offending suffix (".ogg") or MIME type, for the message.
    case notAudio(contentType: String?)
    /// A preview / placeholder file, not the track.
    case placeholder
    case invalidURL
}

/// Health check for the imported custom sources: proves, per source, that
/// its backend still answers — not just that its script loads (the green
/// dot already says that).
///
/// Two phases, because the sources split into two kinds:
/// - Search-capable sources (they declare `search`/`musicSearch`): the
///   probe really searches them for "晴天", the song the Nov 29–30
///   evaluations used — a source whose backend is dead returns nothing
///   or errors. Up to two searchable platforms are tried, in sorted
///   order. An empty answer is retried once (the kw backend is flaky
///   and an empty first answer is often transient, the batch-12
///   lesson). 汽水 (qs) is skipped, like the aggregate search: qs hits
///   can never resolve to a stream.
/// - Playback-only sources (they only declare `musicUrl`, e.g. 星海,
///   K×H): there is nothing to search, so the probe asks them for a
///   real address, the same way playback does — the probe track is the
///   first phase-1 hit on a platform the source declares, turned into
///   an `UnblockQuery` and then `musicInfo` exactly as
///   `CustomUnblockSource` builds it.
///
/// Since batch 16 the address is strictly verified
/// (`CustomUnblockSource.probeURL`, ported from Coda): a non-empty
/// address is not enough — it must answer 2xx, be audio iOS can play,
/// and not be a preview/placeholder file. 非常刀's kw addresses are
/// all 410 and 星海 answers 周杰伦 songs with the same 181 KB voice
/// clip, so both now report 失效 like Coda does, instead of the
/// batch-15 正常. When no phase-1 hit matches any of the source's
/// platforms, the result is 未检测, not 失效 — the source was never
/// exercised, so it must not be called dead.
///
/// The check downloads only the first 42 bytes of an address (a Range
/// request); it never downloads a whole song. Disabled sources are
/// skipped entirely: they are not used, so their health is not reported
/// and not counted.
///
/// The probing lives here as plain static functions; the run itself
/// (`CustomSourceStore.checkHealth`, next to `checkForUpdates`) owns the
/// task groups and the published results, because the store's
/// `@Published private(set)` state can only be written from its own file.
enum SourceHealth {
    /// One source's phase-1 outcome. `result` is nil only for a
    /// playback-only source waiting on phase 2; `hits` carries the
    /// search hits for the phase-2 pool (empty for every other case).
    struct ProbeOutcome: Sendable {
        let id: String
        let result: CustomSourceStore.SourceHealthResult?
        let hits: [SourcedTrack]
    }

    static let probeKeyword = "晴天"
    /// Search attempts stop after this many platforms even when none hit.
    static let maxProbePlatforms = 2
    /// With an unknown duration, an address smaller than this is a placeholder.
    static let placeholderByteFloor = 300_000

    /// One line, for failure details built from error text.
    static func oneLine(_ text: String) -> String {
        text.replacingOccurrences(of: "\r\n", with: " ")
            .replacingOccurrences(of: "\n", with: " ")
            .replacingOccurrences(of: "\r", with: " ")
            .trimmingCharacters(in: .whitespaces)
    }

    /// Maps a strict probe verdict to the failure the row shows.
    /// Returns nil when the address is playable.
    static func failure(from outcome: URLProbeOutcome) -> CustomSourceStore.SourceHealthResult? {
        switch outcome {
        case .playable:
            return nil
        case .deadHTTP(let status):
            if status == 410 || status == 404 {
                return .failed(String(localized: "播放地址已失效（HTTP \(status)）"))
            }
            return .failed(String(localized: "后端错误（HTTP \(status)）"))
        case .timeout:
            return .failed(String(localized: "后端无响应（超时）"))
        case .network:
            return .failed(String(localized: "网络错误"))
        case .notAudio(let contentType):
            return .failed(String(localized: "地址是 \(contentType ?? "未知格式")，iOS 无法播放"))
        case .placeholder:
            return .failed(String(localized: "地址是试听/占位音频"))
        case .invalidURL:
            return .failed(String(localized: "音源没有返回有效地址"))
        }
    }

    static func probe(source: CustomSource) async -> ProbeOutcome {
        let runtime: LXScriptRuntime
        let capabilities: LXScriptRuntime.Capabilities
        do {
            (runtime, capabilities) = try await CustomSourceStore.shared.runtime(for: source.id)
        } catch {
            return ProbeOutcome(id: source.id,
                                result: .failed(String(localized: "加载失败：\(error.localizedDescription)")),
                                hits: [])
        }
        guard !runtime.searchablePlatforms.isEmpty else {
            return ProbeOutcome(id: source.id, result: nil, hits: [])
        }
        // 汽水-only search is not search at all: the aggregate search
        // drops qs hits (they can never resolve to a stream), so a
        // source whose only searchable platform is qs defers to the
        // playback probe like a playback-only source.
        let searchable = runtime.searchablePlatforms.sorted().filter { $0 != "qs" }
        guard !searchable.isEmpty else {
            return ProbeOutcome(id: source.id, result: nil, hits: [])
        }
        // Try each platform in turn: search it, then strictly verify the
        // first usable hit's address. A platform whose addresses are
        // dead does not condemn the source while another platform may
        // still serve a playable address. Failures are ranked by how
        // much they prove: a verified-dead address beats a platform
        // that merely found nothing, which beats a platform that could
        // not be exercised at all — so a later "搜不到歌" never hides
        // an earlier 410.
        var lastVerifyFailure: String?
        var lastSearchFailure: String?
        var lastSkipped: String?
        var allHits: [SourcedTrack] = []
        for platform in searchable.prefix(maxProbePlatforms) {
            let (hits, error) = await searchProbe(runtime: runtime, sourceName: source.name, platform: platform)
            if hits.isEmpty {
                lastSearchFailure = error
                continue
            }
            allHits += hits
            let hit = usableHit(in: hits)
            let verdict = await verifiedAddress(for: hit, runtime: runtime, capabilities: capabilities,
                                                okMessage: String(localized: "搜到 \(hits.count) 首，地址可播"))
            switch verdict.kind {
            case .ok:
                return ProbeOutcome(id: source.id, result: verdict, hits: allHits)
            case .failed:
                lastVerifyFailure = verdict.message
            case .skipped:
                lastSkipped = verdict.message
            }
        }
        if let lastVerifyFailure {
            return ProbeOutcome(id: source.id, result: .failed(lastVerifyFailure), hits: allHits)
        }
        if let lastSearchFailure {
            return ProbeOutcome(id: source.id, result: .failed(lastSearchFailure), hits: allHits)
        }
        if let lastSkipped {
            return ProbeOutcome(id: source.id, result: .skipped(lastSkipped), hits: allHits)
        }
        return ProbeOutcome(id: source.id,
                            result: .failed(String(localized: "搜不到歌")),
                            hits: [])
    }

    /// The first hit that looks like the test song (title contains 晴天),
    /// falling back to the first hit. The search keyword is 晴天, so the
    /// first result is normally the test song itself; the preference only
    /// guards against scripts that pad their results with other songs.
    /// Callers only pass non-empty hit lists.
    private static func usableHit(in hits: [SourcedTrack]) -> SourcedTrack {
        hits.first(where: { $0.title.contains(probeKeyword) }) ?? hits[0]
    }

    /// Searches the probe keyword on one searchable platform. Returns
    /// the hits, or the last failure reason when nothing hit.
    static func searchProbe(runtime: LXScriptRuntime, sourceName: String, platform: String) async -> (hits: [SourcedTrack], error: String?) {
        var lastError: String?
        // An empty answer is retried once after a second: the kw
        // backend drops searches intermittently, and a single empty
        // answer must not condemn the source. A throw or a timeout
        // is not retried — the next platform is tried instead.
        for attempt in 0..<2 {
            do {
                let results = try await AggregatedSearchService.withTimeout(AggregatedSearchService.perPlatformTimeout) {
                    try await runtime.search(platform: platform, keyword: probeKeyword)
                }
                if !results.isEmpty {
                    return (results.map { SourcedTrack(result: $0, sourceName: sourceName) }, nil)
                }
                lastError = String(localized: "搜不到歌")
                if attempt == 0 { try? await Task.sleep(nanoseconds: 1_000_000_000) }
            } catch {
                lastError = error.localizedDescription
                break
            }
        }
        return ([], lastError ?? String(localized: "搜不到歌"))
    }

    /// Fetches an address for one probe track and strictly verifies it
    /// (Coda's probeURL): a non-empty address is not enough, it must
    /// answer 2xx, be audio iOS can play, and not be a preview or
    /// placeholder file. One tier only — the standard token, like Coda —
    /// so the verdict matches Coda's for the same source. Returns the ok
    /// message when an address verifies, the failure otherwise, or
    /// skipped when the track cannot be asked for at all.
    static func verifiedAddress(for hit: SourcedTrack, runtime: LXScriptRuntime, capabilities: LXScriptRuntime.Capabilities, okMessage: String) async -> CustomSourceStore.SourceHealthResult {
        let query = UnblockQuery(origin: Self.provider(for: hit.platform),
                                 title: hit.title,
                                 artists: [hit.artist].filter { !$0.isEmpty },
                                 album: hit.album,
                                 durationMS: hit.durationMS,
                                 lxPlatform: hit.platform,
                                 lxPlatformID: hit.platformSongID)
        let token = CustomUnblockSource.token(for: .standard, declared: capabilities[hit.platform] ?? [])
        do {
            // `musicInfo` is built inside the timeout closure: its
            // `[String: Any]` result is not Sendable, so it must not be
            // captured by the `@Sendable` timeout operation. The query
            // it is built from is Sendable.
            let address = try await AggregatedSearchService.withTimeout(AggregatedSearchService.perPlatformTimeout) {
                guard let info = CustomUnblockSource.musicInfo(platform: hit.platform, query: query) else {
                    throw ProbeError.noMusicInfo
                }
                return try await runtime.musicURL(platform: hit.platform, quality: token, musicInfo: info)
            }
            if address.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                return .failed(String(localized: "音源没有返回有效地址"))
            }
            if let failure = Self.failure(from: await CustomUnblockSource.probeURL(address, durationMS: hit.durationMS)) {
                return failure
            }
            return .ok(okMessage)
        } catch ProbeError.noMusicInfo {
            return .skipped(String(localized: "没有可用的试播歌曲"))
        } catch AggregatedSearchError.timedOut {
            // The musicURL call sits inside a 12-second `withTimeout`,
            // which always fires before the runtime's own 15-second
            // `callTimeout` — so this, not the `requestTimedOut` catch
            // below, is the timeout that actually fires.
            return .failed(String(localized: "取地址超时（12 秒）"))
        } catch LXScriptRuntime.RuntimeError.requestTimedOut {
            return .failed(String(localized: "取地址超时（15 秒）"))
        } catch LXScriptRuntime.RuntimeError.script(let message) {
            let emptyAddress = String(localized: "音源没有返回有效地址")
            if message == emptyAddress { return .failed(emptyAddress) }
            return .failed(String(localized: "拿不到播放地址：\(Self.oneLine(message))"))
        } catch {
            return .failed(String(localized: "拿不到播放地址：\(Self.oneLine(error.localizedDescription))"))
        }
    }

    static func playbackProbe(source: CustomSource, hits: [SourcedTrack]) async -> ProbeOutcome {
        let runtime: LXScriptRuntime
        let capabilities: LXScriptRuntime.Capabilities
        do {
            (runtime, capabilities) = try await CustomSourceStore.shared.runtime(for: source.id)
        } catch {
            return ProbeOutcome(id: source.id,
                                result: .failed(String(localized: "加载失败：\(error.localizedDescription)")),
                                hits: [])
        }
        // A script that loads but declares no platform at all is dead,
        // not untested: the store's own load verdict says the same. This
        // check comes first — with no capabilities, no probe hit can
        // match below, and the outcome would wrongly read as 未检测.
        guard !capabilities.isEmpty else {
            return ProbeOutcome(id: source.id,
                                result: .failed(String(localized: "脚本没有声明可用的平台")),
                                hits: [])
        }
        guard let hit = hits.first(where: { capabilities[$0.platform] != nil }) else {
            return ProbeOutcome(id: source.id,
                                result: .skipped(String(localized: "没有可用的试播歌曲")),
                                hits: [])
        }
        let result = await verifiedAddress(for: hit, runtime: runtime, capabilities: capabilities,
                                           okMessage: String(localized: "拿到播放地址，可播"))
        return ProbeOutcome(id: source.id, result: result, hits: [])
    }

    /// The probe track carries no usable platform ID, so no `musicInfo`
    /// — and therefore no address — can be asked for.
    private enum ProbeError: Error {
        case noMusicInfo
    }

    /// The neutral carrier for a probe hit's platform, mirroring
    /// `SourcedTrack.providerSong()`: Migu has no provider and rides on
    /// NetEase, like any unknown platform.
    private static func provider(for platform: String) -> MusicProvider {
        switch platform {
        case "tx": return .qq
        case "kg": return .kugou
        case "kw": return .bodian
        case "qs": return .qishui
        default: return .netease
        }
    }
}

extension CustomSourceStore.SourceHealthResult {
    static func ok(_ message: String) -> Self {
        Self(kind: .ok, message: message)
    }

    static func failed(_ message: String) -> Self {
        Self(kind: .failed, message: message)
    }

    static func skipped(_ message: String) -> Self {
        Self(kind: .skipped, message: message)
    }
}
