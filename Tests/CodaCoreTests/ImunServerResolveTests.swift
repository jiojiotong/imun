import Foundation
import Testing
@testable import CodaCore

@Suite("imun server resolve")
struct ImunServerResolveTests {
    private func body(_ request: ImunResolveRequest) throws -> [String: Any] {
        let data = try JSONEncoder().encode(request)
        return try #require(JSONSerialization.jsonObject(with: data) as? [String: Any])
    }

    @Test func requestCarriesLXIdentityAndHandles() throws {
        var query = UnblockQuery(origin: .netease, title: "晴天", artists: ["周杰伦", ""],
                                 album: "叶惠美", durationMS: 269_000,
                                 lxPlatform: "wy", lxPlatformID: "186016")
        query.qqMid = "0039MnYb0qxYhV"
        query.qqMediaMid = "0039MnYb0qxYhV"
        query.kugouHash = "ABCDEF"
        query.kugouAlbumAudioID = "12345"
        let json = try body(ImunResolveRequest(query: query, quality: nil))
        #expect(json["title"] as? String == "晴天")
        #expect(json["artists"] as? [String] == ["周杰伦"])
        #expect(json["album"] as? String == "叶惠美")
        #expect(json["duration_ms"] as? Int == 269_000)
        #expect(json["platform"] as? String == "wy")
        #expect(json["platform_id"] as? String == "186016")
        #expect(json["qq_mid"] as? String == "0039MnYb0qxYhV")
        #expect(json["qq_media_mid"] as? String == "0039MnYb0qxYhV")
        #expect(json["kugou_hash"] as? String == "ABCDEF")
        #expect(json["kugou_album_audio_id"] as? String == "12345")
        #expect(json["quality"] as? String == "auto")
    }

    @Test func requestSpellsAbsentHandlesAsNull() throws {
        let query = UnblockQuery(origin: .qishui, title: "歌", artists: ["歌手"],
                                 album: "", durationMS: -5)
        let json = try body(ImunResolveRequest(query: query, quality: .lossless))
        #expect(json["platform"] as? String == "qs")
        #expect(json["platform_id"] is NSNull)
        #expect(json["qq_mid"] is NSNull)
        #expect(json["qq_media_mid"] is NSNull)
        #expect(json["kugou_hash"] is NSNull)
        #expect(json["kugou_album_audio_id"] is NSNull)
        #expect(json["duration_ms"] as? Int == 0)
        #expect(json["quality"] as? String == "flac")
    }

    @Test func prefetchPurposeEncodesOnlyWhenAsked() throws {
        let query = UnblockQuery(origin: .qishui, title: "歌", artists: ["歌手"],
                                 album: "", durationMS: 1000)
        let playback = try body(ImunResolveRequest(query: query, quality: .lossless))
        #expect(playback["purpose"] == nil)
        let fill = try body(ImunResolveRequest(query: query, quality: .lossless,
                                               purpose: "prefetch"))
        #expect(fill["purpose"] as? String == "prefetch")
    }

    @Test func requestFallsBackToOriginPlatform() throws {
        // No LX identity: the origin names the platform, and only the
        // QQ mid / KuGou hash double as its song ID.
        var qq = UnblockQuery(origin: .qq, title: "歌", artists: [], album: "", durationMS: 1)
        qq.qqMid = "mid1"
        #expect(ImunResolveRequest.carriedPlatform(for: qq).platform == "tx")
        #expect(ImunResolveRequest.carriedPlatform(for: qq).id == "mid1")

        var kugou = UnblockQuery(origin: .kugou, title: "歌", artists: [], album: "", durationMS: 1)
        kugou.kugouHash = "HASH1"
        #expect(ImunResolveRequest.carriedPlatform(for: kugou).platform == "kg")
        #expect(ImunResolveRequest.carriedPlatform(for: kugou).id == "HASH1")

        let netease = UnblockQuery(origin: .netease, title: "歌", artists: [], album: "", durationMS: 1)
        #expect(ImunResolveRequest.carriedPlatform(for: netease).platform == "wy")
        #expect(ImunResolveRequest.carriedPlatform(for: netease).id == nil)

        let bodian = UnblockQuery(origin: .bodian, title: "歌", artists: [], album: "", durationMS: 1)
        #expect(ImunResolveRequest.carriedPlatform(for: bodian).platform == "kw")
        #expect(ImunResolveRequest.carriedPlatform(for: bodian).id == nil)
    }

    @Test func requestIgnoresUnusableLXIdentity() throws {
        // An unknown platform code, or a known one with an empty ID,
        // must not shadow the origin platform.
        let unknown = UnblockQuery(origin: .qq, title: "歌", artists: [], album: "",
                                   durationMS: 1, lxPlatform: "xx", lxPlatformID: "9")
        #expect(ImunResolveRequest.carriedPlatform(for: unknown).platform == "tx")

        let emptyID = UnblockQuery(origin: .netease, title: "歌", artists: [], album: "",
                                   durationMS: 1, lxPlatform: "kw", lxPlatformID: "  ")
        #expect(ImunResolveRequest.carriedPlatform(for: emptyID).platform == "wy")
        #expect(ImunResolveRequest.carriedPlatform(for: emptyID).id == nil)

        // A carried LX identity wins over the origin: that is the ID
        // the scripts can actually be asked with.
        let carried = UnblockQuery(origin: .netease, title: "歌", artists: [], album: "",
                                   durationMS: 1, lxPlatform: "kw", lxPlatformID: "MUSIC_1")
        #expect(ImunResolveRequest.carriedPlatform(for: carried).platform == "kw")
        #expect(ImunResolveRequest.carriedPlatform(for: carried).id == "MUSIC_1")
    }

    @Test func qualityTokensMapBothWays() {
        #expect(ImunResolveQuality.token(for: nil) == "auto")
        #expect(ImunResolveQuality.token(for: .standard) == "128k")
        #expect(ImunResolveQuality.token(for: .higher) == "320k")
        #expect(ImunResolveQuality.token(for: .exhigh) == "320k")
        #expect(ImunResolveQuality.token(for: .lossless) == "flac")
        #expect(ImunResolveQuality.token(for: .hires) == "flac24bit")
        #expect(ImunResolveQuality.token(for: .jyeffect) == "flac24bit")
        #expect(ImunResolveQuality.token(for: .sky) == "flac24bit")
        #expect(ImunResolveQuality.token(for: .jymaster) == "flac24bit")

        #expect(ImunResolveQuality.audioQuality(forToken: "128k") == .standard)
        #expect(ImunResolveQuality.audioQuality(forToken: "320k") == .exhigh)
        #expect(ImunResolveQuality.audioQuality(forToken: "flac") == .lossless)
        #expect(ImunResolveQuality.audioQuality(forToken: "flac24bit") == .hires)
        #expect(ImunResolveQuality.audioQuality(forToken: "auto") == nil)
        #expect(ImunResolveQuality.audioQuality(forToken: "ogg") == nil)
        #expect(ImunResolveQuality.audioQuality(forToken: nil) == nil)
    }

    @Test func parsesSuccessfulResponse() throws {
        let json = """
        {"url":"https://cdn.example.com/song.flac","source_name":"fish_music",
         "source_id":7,"platform":"wy","quality":"flac","resolve_ms":312,
         "attempts":[
           {"source_name":"dead","source_id":3,"platform":"wy","quality":"flac",
            "result":"fail","reason":"HTTP 410","duration_ms":120},
           {"source_name":"fish_music","source_id":7,"platform":"wy",
            "quality":"flac","result":"success","reason":"","duration_ms":190}]}
        """
        let result = try JSONDecoder().decode(ImunResolveResult.self, from: Data(json.utf8))
        #expect(result.url == "https://cdn.example.com/song.flac")
        #expect(result.sourceName == "fish_music")
        #expect(result.sourceID == "7")
        #expect(result.platform == "wy")
        #expect(result.quality == "flac")
        #expect(result.resolveMS == 312)
        #expect(result.attempts.count == 2)
        #expect(result.attempts.first?.reason == "HTTP 410")
        #expect(result.attempts.first?.durationMS == 120)
        let stream = try #require(result.stream)
        #expect(stream.url.absoluteString == "https://cdn.example.com/song.flac")
        #expect(stream.quality == .lossless)
        #expect(stream.title == AudioQualityOption.unifiedTitle(quality: .lossless))
    }

    @Test func responseToleratesMissingAndOddFields() throws {
        // Only the URL is load-bearing: no attempts, a string ID, an
        // unknown quality token still yields a playable stream with
        // no tier to show.
        let json = """
        {"url":"http://cdn.example.com/a.mp3","source_id":"src-1","quality":"ogg"}
        """
        let result = try JSONDecoder().decode(ImunResolveResult.self, from: Data(json.utf8))
        #expect(result.sourceName == nil)
        #expect(result.sourceID == "src-1")
        #expect(result.resolveMS == nil)
        #expect(result.attempts.isEmpty)
        let stream = try #require(result.stream)
        #expect(stream.quality == nil)
        #expect(stream.title == nil)
    }

    @Test func responseWithoutUsableURLYieldsNoStream() throws {
        let notHTTP = #"{"url":"file:///tmp/song.flac","quality":"flac"}"#
        let result = try JSONDecoder().decode(ImunResolveResult.self, from: Data(notHTTP.utf8))
        #expect(result.stream == nil)

        let missing = #"{"source_name":"x","quality":"flac","attempts":[]}"#
        #expect(throws: DecodingError.self) {
            try JSONDecoder().decode(ImunResolveResult.self, from: Data(missing.utf8))
        }
    }

    @Test func serverResolveTimeoutCoversServerBudget() {
        // Server race budget is 9s; the client cap sits above it
        // with margin for mobile-network jitter.
        #expect(ImunServerAPI.serverResolveTimeout == 14)
        // The resolver's attempt bound sits above the request cap:
        // below it, a late server answer was cancelled away and
        // the timeout reached the player with no recorded reason.
        #expect(UnblockResolver.musicSourceTimeout > ImunServerAPI.serverResolveTimeout)
        // Cache-fill requests cap at serverResolveTimeout + 4
        // (the server's background budget); the attempt bound
        // around them must sit above that cap too, or a 16-18s
        // answer is cancelled away and the tap re-resolves cold.
        #expect(UnblockResolver.prefetchMusicSourceTimeout
                > ImunServerAPI.serverResolveTimeout + 4)
    }

    @Test func failureMessagesNameTheServerFailure() {
        // No local fallback exists, so the toast reason is the whole
        // story: logged out, not found, and transport failures each
        // read as themselves.
        #expect(CustomUnblockSource.failureMessage(for: ImunAPIError.unauthorized)
                == "请先登录 imun 账号")
        #expect(CustomUnblockSource.failureMessage(
                    for: ImunAPIError.serverStatus(404, "没有可用的音源"))
                == "没有可用的音源")
        #expect(CustomUnblockSource.failureMessage(
                    for: ImunAPIError.serverStatus(429, "操作太频繁，请稍后再试"))
                == "操作太频繁，请稍后再试")
        #expect(CustomUnblockSource.failureMessage(for: URLError(.timedOut))
                == "服务器解析超时")
        #expect(CustomUnblockSource.failureMessage(for: URLError(.notConnectedToInternet))
                == "无网络，服务器解析失败")
        #expect(CustomUnblockSource.failureMessage(for: ImunAPIError.decoding)
                == "服务器解析失败")
        // send() reduces a transport timeout to a generic
        // wording; the resolve toast names the layer, matching
        // the resolver's own bound.
        #expect(CustomUnblockSource.failureMessage(
                    for: ImunAPIError.server("请求超时，请稍后重试"))
                == "服务器解析超时")
    }

    @Test func onlyDefinitiveMissesAreRemembered() {
        // The 60-second failure memory may only hold "every
        // source was asked and none has this song". Transient or
        // fixable states resolve for real on the retry the toast
        // promised.
        #expect(CustomUnblockSource.failureIsRememberable("全部音源都没有返回可播地址"))
        #expect(CustomUnblockSource.failureIsRememberable("音乐源里没找到这首歌"))
        for transient in ["服务器解析超时", "无网络，服务器解析失败",
                          "请先登录 imun 账号", "没有可用的音源",
                          "操作太频繁，请稍后再试", "服务器解析失败",
                          "服务器返回的播放地址无效", "imun 服务暂时不可用，请稍后重试"] {
            #expect(!CustomUnblockSource.failureIsRememberable(transient))
        }
        #expect(!CustomUnblockSource.failureIsRememberable(nil))
    }

    @Test func failureMemoryIsScopedAndExpires() async {
        let memory = UnblockFailureMemory()
        let query = UnblockQuery(origin: .netease, title: "记忆测试歌",
                                 artists: ["歌手"], album: "", durationMS: 1000)
        let start = Date(timeIntervalSince1970: 1_000_000)
        await memory.rememberMiss(.custom, query, quality: .lossless,
                                  purpose: .playback, accountID: 7,
                                  reason: "全部音源都没有返回可播地址", now: start)
        // Same song+tier+account inside the minute: remembered,
        // with its reason for the toast.
        let hit = await memory.rememberedMiss(
            .custom, query, quality: .lossless, purpose: .playback,
            accountID: 7, now: start.addingTimeInterval(59))
        #expect(hit == .some("全部音源都没有返回可播地址"))
        // Another tier, another account, or a quality switch is
        // not blocked by this miss.
        #expect(await memory.rememberedMiss(
            .custom, query, quality: .standard, purpose: .playback,
            accountID: 7, now: start) == nil)
        #expect(await memory.rememberedMiss(
            .custom, query, quality: .lossless, purpose: .playback,
            accountID: 8, now: start) == nil)
        #expect(await memory.rememberedMiss(
            .custom, query, quality: .lossless, purpose: .qualitySwitch,
            accountID: 7, now: start) == nil)
        // Past the lifetime it resolves for real again (and a
        // relaunch starts empty: the memory is in-process only).
        #expect(await memory.rememberedMiss(
            .custom, query, quality: .lossless, purpose: .playback,
            accountID: 7,
            now: start.addingTimeInterval(UnblockFailureMemory.lifetime + 1)) == nil)
        // A success forgets the miss at once.
        await memory.rememberMiss(.custom, query, quality: .lossless,
                                  purpose: .playback, accountID: 7,
                                  reason: "全部音源都没有返回可播地址", now: start)
        await memory.forgetMiss(.custom, query, quality: .lossless,
                                purpose: .playback, accountID: 7)
        #expect(await memory.rememberedMiss(
            .custom, query, quality: .lossless, purpose: .playback,
            accountID: 7, now: start) == nil)
    }

    @Test func lastFailureReasonIsTakenOnceForItsTitle() {
        CustomUnblockSource.recordFailure(title: "失败槽测试歌", reason: "服务器解析超时")
        #expect(CustomUnblockSource.takeLastFailureReason(forTitle: "别的歌") == nil)
        #expect(CustomUnblockSource.takeLastFailureReason(forTitle: "失败槽测试歌")
                == "服务器解析超时")
        #expect(CustomUnblockSource.takeLastFailureReason(forTitle: "失败槽测试歌") == nil)
    }

    @Test func qualityOptionsListTheServerTiers() async throws {
        // No per-song probing: the menu lists the four LX tiers and
        // the switch resolves on the server.
        let query = UnblockQuery(origin: .netease, title: "歌", artists: ["歌手"],
                                 album: "", durationMS: 1)
        let options = try await CustomUnblockSource().qualityOptions(query)
        #expect(options.map(\.quality) == [.standard, .exhigh, .lossless, .hires])
    }
}
