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
/// plus an ordering rule; the queue itself always comes from the custom
/// sources (see `AggregatedSearchService`).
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
        let artists = ImunListeningHistory.topArtists(limit: 3)
        return artists.isEmpty ? keywords : artists
    }

    static let all: [ImunMode] = [
        .init(id: "default", title: String(localized: "默认推荐"), icon: "sparkles",
              keywords: ["热门", "流行"], sort: .asReturned),
        .init(id: "familiar", title: String(localized: "熟悉模式"), icon: "heart.fill",
              keywords: ["周杰伦", "林俊杰", "陈奕迅"], sort: .familiar),
        .init(id: "fresh", title: String(localized: "新鲜模式"), icon: "leaf.fill",
              keywords: ["新歌", "热门"], sort: .shuffled),
        .init(id: "chill", title: String(localized: "Chill 放松"), icon: "cloud.moon.fill",
              keywords: ["轻音乐", "纯音乐", "钢琴曲"], sort: .asReturned),
        .init(id: "happy", title: String(localized: "快乐时光"), icon: "sun.max.fill",
              keywords: ["快乐", "开心"], sort: .asReturned),
        .init(id: "emo", title: String(localized: "深夜 EMO"), icon: "moon.fill",
              keywords: ["伤感", "深夜", "失恋"], sort: .asReturned),
        .init(id: "sleep", title: String(localized: "助眠模式"), icon: "bed.double.fill",
              keywords: ["助眠", "轻音乐", "摇篮曲"], sort: .asReturned),
        .init(id: "dj", title: String(localized: "DJ 模式"), icon: "hifispeaker.fill",
              keywords: ["DJ", "电音"], sort: .asReturned),
        .init(id: "workout", title: String(localized: "动感健身"), icon: "figure.run",
              keywords: ["动感", "健身", "运动"], sort: .asReturned),
        .init(id: "douyin", title: String(localized: "抖音漫游"), icon: "music.note",
              keywords: ["抖音热门", "热门"], sort: .asReturned),
        .init(id: "shower", title: String(localized: "洗澡"), icon: "shower.fill",
              keywords: ["洗澡歌", "快乐"], sort: .asReturned),
        .init(id: "electronic", title: String(localized: "电音"), icon: "waveform",
              keywords: ["电音", "电子音乐"], sort: .asReturned),
    ]
}

/// Login-free play history: artist play counts in UserDefaults, recorded
/// whenever a mode queue starts playing. Familiar mode reads this; nothing
/// leaves the device.
enum ImunListeningHistory {
    private static let key = "imun.listenedArtists"
    private static let limit = 50

    static func record(artists: [String]) {
        var counts: [String: Int] = [:]
        for (artist, value) in UserDefaults.standard.dictionary(forKey: key) ?? [:] {
            if let number = value as? NSNumber { counts[artist] = number.intValue }
        }
        for artist in artists where !artist.isEmpty {
            counts[artist, default: 0] += 1
        }
        if counts.count > limit {
            counts = Dictionary(uniqueKeysWithValues:
                counts.sorted { $0.value > $1.value }.prefix(limit).map { ($0.key, $0.value) })
        }
        UserDefaults.standard.set(counts, forKey: key)
    }

    static func topArtists(limit: Int = 3) -> [String] {
        (UserDefaults.standard.dictionary(forKey: key) ?? [:])
            .compactMap { (artist, value) -> (String, Int)? in
                guard let number = value as? NSNumber else { return nil }
                return (artist, number.intValue)
            }
            .sorted { $0.1 > $1.1 }
            .prefix(limit)
            .map(\.0)
    }
}
