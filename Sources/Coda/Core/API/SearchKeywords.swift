import Foundation

/// Search-page keyword chips: hot or default words for an empty field,
/// input suggestions otherwise. Each platform uses its own endpoint.
enum SearchKeywords {
    /// The keyword as the server sees it: invisible format/bidi
    /// scalars (zero-width, tag characters, variation selectors)
    /// removed, surrounding whitespace trimmed. A query made
    /// only of them is blank here instead of a server 422 the
    /// retry button replayed (dig500-i).
    static func cleaned(_ keyword: String) -> String {
        func invisible(_ value: UInt32) -> Bool {
            switch value {
            case 0x00AD, 0x061C, 0x180E, 0xFEFF, 0xE0001,
                 0x200B...0x200F, 0x202A...0x202E, 0x2060...0x206F,
                 0xFE00...0xFE0F, 0xFFF9...0xFFFB,
                 0xE0020...0xE007F, 0xE0100...0xE01EF:
                return true
            default:
                return false
            }
        }
        let scalars = keyword.unicodeScalars.filter {
            !invisible($0.value)
        }
        return String(String.UnicodeScalarView(scalars))
            .trimmingCharacters(in: .whitespacesAndNewlines)
    }

    static func load(provider: MusicProvider, keyword: String, limit: Int = 8) async throws -> [String] {
        let keyword = cleaned(keyword)
        let limit = max(limit, 0)
        let words: [String]
        switch provider {
        case .qq:
            let api = QQMusicAPI.shared
            words = try await keyword.isEmpty ? api.hotKeys(limit: limit) : api.searchSuggestions(keyword: keyword)
        case .kugou:
            let api = KugouMusicAPI.shared
            words = try await keyword.isEmpty ? api.hotWords(limit: limit) : api.searchSuggestions(keyword: keyword, limit: limit)
        case .qishui:
            let api = QishuiMusicAPI.shared
            words = try await keyword.isEmpty ? api.hotSearchWords(limit: limit) : api.searchSuggestions(keyword: keyword, limit: limit)
        case .bodian:
            let api = BodianMusicAPI.shared
            words = try await keyword.isEmpty ? api.hotSearchWords() : api.searchSuggestions(keyword: keyword)
        case .netease:
            if keyword.isEmpty {
                words = try await NeteaseAPI.searchDefaultKeyword().map { [$0] } ?? []
            } else if let body = try await NeteaseAPI.searchSuggest(keyword) {
                words = neteaseNames(body)
            } else {
                words = []
            }
        }
        // Every platform's chips get the same trim/dedupe/
        // exclude/limit pass: only bodian/netease had it, so
        // QQ hot keys rendered blank and duplicate chips and
        // suggestions could repeat the keyword itself.
        return unique(words, excluding: keyword, limit: limit)
    }

    static func neteaseNames(_ body: NeteaseAPI.SearchSuggestResponse.Body) -> [String] {
        var names: [String] = (body.songs ?? []).map(\.name)
        names.append(contentsOf: (body.artists ?? []).map(\.name))
        names.append(contentsOf: (body.albums ?? []).map(\.name))
        names.append(contentsOf: (body.playlists ?? []).map(\.name))
        return names
    }

    static func unique(_ values: [String], excluding keyword: String, limit: Int) -> [String] {
        var seen = Set<String>()
        return Array(values.compactMap { value -> String? in
            let text = cleaned(value)
            return text.isEmpty || text == keyword || !seen.insert(text).inserted ? nil : text
        }.prefix(max(limit, 0)))
    }
}
