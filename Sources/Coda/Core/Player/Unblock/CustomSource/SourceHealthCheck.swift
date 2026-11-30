import Foundation

/// Health check for the imported custom sources: proves, per source, that
/// its backend still answers — not just that its script loads (the green
/// dot already says that).
///
/// Two phases, because the sources split into two kinds:
/// - Search-capable sources (they declare `search`/`musicSearch`): the
///   probe really searches them for "晴天", the song the Nov 29–30
///   evaluations used — a source whose backend is dead returns nothing
///   or errors. Up to two searchable platforms are tried, in sorted
///   order, stopping at the first hit; an empty answer is retried once
///   (the kw backend is flaky and an empty first answer is often
///   transient, the batch-12 lesson). 汽水 (qs) is skipped, like the
///   aggregate search: qs hits can never resolve to a stream.
/// - Playback-only sources (they only declare `musicUrl`, e.g. 星海,
///   K×H): there is nothing to search, so the probe asks them for a
///   real address, the same way playback does — the probe track is the
///   first phase-1 hit on a platform the source declares, turned into
///   an `UnblockQuery` and then `musicInfo` exactly as
///   `CustomUnblockSource` builds it. A non-empty address is 正常; a
///   throw or an empty address is 失效. When no phase-1 hit matches any
///   of the source's platforms, the result is 未检测, not 失效 — the
///   source was never exercised, so it must not be called dead.
///
/// The check proves the backend answered and handed out an address; it
/// does not download audio, so a URL that later 410s at playback is
/// still 正常 here. Disabled sources are skipped entirely: they are not
/// used, so their health is not reported and not counted.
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

    static func probe(source: CustomSource) async -> ProbeOutcome {
        let runtime: LXScriptRuntime
        do {
            (runtime, _) = try await CustomSourceStore.shared.runtime(for: source.id)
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
        let (hits, error) = await searchProbe(runtime: runtime, sourceName: source.name, platforms: searchable)
        if hits.isEmpty {
            return ProbeOutcome(id: source.id,
                                result: .failed(error ?? String(localized: "搜不到歌")),
                                hits: [])
        }
        return ProbeOutcome(id: source.id,
                            result: .ok(String(localized: "搜到 \(hits.count) 首")),
                            hits: hits)
    }

    /// Searches the probe keyword on the given searchable platforms
    /// (sorted, 汽水 excluded, at most two), stopping at the first hit.
    /// Returns the hits, or the last failure reason when nothing hit.
    static func searchProbe(runtime: LXScriptRuntime, sourceName: String, platforms: [String]) async -> (hits: [SourcedTrack], error: String?) {
        var lastError: String?
        for platform in platforms.prefix(maxProbePlatforms) {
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
        }
        return ([], lastError ?? String(localized: "搜不到歌"))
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
        let query = UnblockQuery(origin: Self.provider(for: hit.platform),
                                 title: hit.title,
                                 artists: [hit.artist].filter { !$0.isEmpty },
                                 album: hit.album,
                                 durationMS: hit.durationMS,
                                 lxPlatform: hit.platform,
                                 lxPlatformID: hit.platformSongID)
        // Try up to two declared tiers, lowest first: real playback falls
        // through tiers the same way, so a 128k-only outage must not
        // condemn a source whose 320k still answers.
        let declared = capabilities[hit.platform] ?? []
        let tokens = (CustomUnblockSource.tokenOrder.filter { declared.contains($0) }
            + declared.filter { !CustomUnblockSource.tokenOrder.contains($0) }).prefix(2)
        guard !tokens.isEmpty else {
            return ProbeOutcome(id: source.id,
                                result: .skipped(String(localized: "未声明可用音质")),
                                hits: [])
        }
        var lastError: String?
        for token in tokens {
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
                if !address.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                    return ProbeOutcome(id: source.id,
                                        result: .ok(String(localized: "拿到播放地址")),
                                        hits: [])
                }
                lastError = String(localized: "没有返回播放地址")
            } catch ProbeError.noMusicInfo {
                return ProbeOutcome(id: source.id,
                                    result: .skipped(String(localized: "没有可用的试播歌曲")),
                                    hits: [])
            } catch {
                lastError = error.localizedDescription
            }
        }
        return ProbeOutcome(id: source.id,
                            result: .failed(lastError ?? String(localized: "没有返回播放地址")),
                            hits: [])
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
