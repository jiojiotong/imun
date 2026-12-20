import Foundation

/// How a mode turns its keywords into a queue.
enum ImunModeSort {
    /// Keep the aggregated order: exact title matches first.
    case asReturned
    /// Search the artists this device has played most, then shuffle.
    case familiar
    /// Search the keywords, then shuffle the results.
    case shuffled
}

/// One listening-mode tile on the imun home page. The modes are a local,
/// static list: no account, no server. A mode is a bag of search keywords
/// plus an ordering rule; the queue itself comes from catalog search,
/// and playback resolves on the server.
struct ImunMode: Identifiable, Hashable {
    let id: String
    let title: String
    /// SF Symbol name for the tile icon.
    let icon: String
    let keywords: [String]
    let sort: ImunModeSort

    /// Keywords to search when the mode is tapped. Familiar mode searches
    /// the artists this device has played most; with no history yet it
    /// falls back to its seed keywords.
    func keywordsForPlayback() -> [String] {
        guard sort == .familiar else { return keywords }
        let artists = ImunListeningHistory.topArtists(limit: 6)
        return artists.isEmpty ? keywords : artists
    }

    // Keywords are measured, not guessed: every word below returned a hit
    // on 非常刀/溯音 kw in the 2026-11-29 fast probe
    // (sources/diag-keywords-fast.log: 40 good, 17 bad). The kw endpoint
    // returns one song per page and pages 2–3 usually fail, so a keyword
    // yields at most ~3 songs — a mode needs 8 keywords to build a real
    // queue (before: 2–3 keywords → 2–3 songs after dedupe).
    // Dropped 2026-11-29: 班得瑞, 新歌, 嗨曲, 洗澡 — all batch-3 good,
    // but 0 twice in the fast probe while neighbours hit, so they no
    // longer return hits; 林俊杰 returns code -2 outright. Generic mood
    // words ("热门", "流行", "快乐", "DJ", "电音", "助眠" …) return 0
    // hits on kw and must not be used — a mode whose keywords all miss
    // builds an empty queue. If a word stops returning hits, replace it
    // with a measured one; do not invent a new generic word.
    static let all: [ImunMode] = [
        .init(id: "default", title: String(localized: "默认推荐"), icon: "sparkles",
              keywords: ["周杰伦", "陈奕迅", "薛之谦", "邓紫棋", "李荣浩", "刘德华", "张学友", "热门歌曲"], sort: .asReturned),
        .init(id: "familiar", title: String(localized: "熟悉模式"), icon: "heart.fill",
              keywords: ["周杰伦", "陈奕迅", "薛之谦", "刘德华", "张学友", "凤凰传奇", "刀郎", "热门歌曲"], sort: .familiar),
        .init(id: "fresh", title: String(localized: "新鲜模式"), icon: "leaf.fill",
              keywords: ["薛之谦", "热门歌曲", "周杰伦", "陈奕迅", "邓紫棋", "李荣浩", "毛不易", "汪苏泷"], sort: .shuffled),
        .init(id: "chill", title: String(localized: "Chill 放松"), icon: "cloud.moon.fill",
              keywords: ["纯音乐", "钢琴曲", "久石让", "轻音乐", "古筝", "月光曲", "梦中的婚礼", "孙燕姿"], sort: .asReturned),
        .init(id: "happy", title: String(localized: "快乐时光"), icon: "sun.max.fill",
              keywords: ["小苹果", "最炫民族风", "好运来", "恭喜发财", "凤凰传奇", "孤勇者", "周杰伦", "陈奕迅"], sort: .asReturned),
        .init(id: "emo", title: String(localized: "深夜 EMO"), icon: "moon.fill",
              keywords: ["伤感", "失恋", "薛之谦", "陈奕迅", "演员", "体面", "周杰伦", "邓紫棋"], sort: .asReturned),
        .init(id: "sleep", title: String(localized: "助眠模式"), icon: "bed.double.fill",
              keywords: ["纯音乐", "钢琴曲", "梦中的婚礼", "久石让", "轻音乐", "摇篮曲", "月光曲", "古筝"], sort: .asReturned),
        .init(id: "dj", title: String(localized: "DJ 模式"), icon: "hifispeaker.fill",
              keywords: ["DJ舞曲", "电音版", "Alan Walker", "电子", "动感", "运动", "逆战", "最炫民族风"], sort: .asReturned),
        .init(id: "workout", title: String(localized: "动感健身"), icon: "figure.run",
              keywords: ["动感", "运动", "逆战", "最炫民族风", "孤勇者", "小苹果", "凤凰传奇", "周杰伦"], sort: .asReturned),
        .init(id: "douyin", title: String(localized: "抖音漫游"), icon: "music.note",
              keywords: ["热门歌曲", "小苹果", "孤勇者", "周杰伦", "陈奕迅", "薛之谦", "邓紫棋", "凤凰传奇"], sort: .asReturned),
        .init(id: "shower", title: String(localized: "洗澡"), icon: "shower.fill",
              keywords: ["小苹果", "孤勇者", "好运来", "恭喜发财", "周杰伦", "陈奕迅", "薛之谦", "最炫民族风"], sort: .asReturned),
        .init(id: "electronic", title: String(localized: "电音"), icon: "waveform",
              keywords: ["Alan Walker", "电音版", "电子", "DJ舞曲", "动感", "运动", "逆战", "孤勇者"], sort: .asReturned),
    ]
}

/// Login-free play history: artist play counts in UserDefaults, recorded
/// whenever a mode queue starts playing. Familiar mode reads this; nothing
/// leaves the device.
enum ImunListeningHistory {
    private static let key = "imun.listenedArtists"
    private static let limit = 50

    private static let maximumCount = 1_000_000

    static func normalizedCounts(_ raw: [String: Any]) -> [String: Int] {
        var counts: [String: Int] = [:]
        for (artist, value) in raw {
            let name = artist.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !name.isEmpty, let number = value as? NSNumber else { continue }
            let count = min(maximumCount, max(0, number.intValue))
            guard count > 0 else { continue }
            counts[name] = min(maximumCount, (counts[name] ?? 0) + count)
        }
        return counts
    }

    static func rankedArtists(_ counts: [String: Int], limit: Int) -> [String] {
        guard limit > 0 else { return [] }
        return counts
            .filter { $0.value > 0 }
            .sorted {
                if $0.value != $1.value { return $0.value > $1.value }
                return $0.key.localizedStandardCompare($1.key) == .orderedAscending
            }
            .prefix(limit)
            .map(\.key)
    }

    static func record(artists: [String]) {
        var counts = normalizedCounts(UserDefaults.standard.dictionary(forKey: key) ?? [:])
        var seen = Set<String>()
        for artist in artists {
            let name = artist.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !name.isEmpty, seen.insert(name).inserted else { continue }
            counts[name] = min(maximumCount, (counts[name] ?? 0) + 1)
        }
        if counts.count > limit {
            let keep = Set(rankedArtists(counts, limit: limit))
            counts = counts.filter { keep.contains($0.key) }
        }
        UserDefaults.standard.set(counts, forKey: key)
    }

    static func topArtists(limit: Int = 3) -> [String] {
        rankedArtists(
            normalizedCounts(UserDefaults.standard.dictionary(forKey: key) ?? [:]),
            limit: limit)
    }
}
