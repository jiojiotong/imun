import Foundation

/// Product facts shown on the About page. Values come from the bundle's
/// Info.plist, which the build fills from `Config/AppIdentity.xcconfig`.
struct AppAboutInfo {
    let name: String
    let version: String
    let build: String
    let commit: String?
    let repository: String
    let developer: String

    init(bundle: Bundle = .main, repository: String = CodaIdentity.releaseRepository) {
        let info = bundle.infoDictionary ?? [:]
        func value(_ key: String) -> String? {
            (info[key] as? String)
                .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
                .flatMap { text in
                    // An unexpanded build-setting placeholder is not a
                    // value: showing "$(CODA_DEVELOPER_NAME)" on the
                    // About page helps nobody.
                    text.isEmpty || (text.hasPrefix("$(") && text.hasSuffix(")")) ? nil : text
                }
        }
        self.repository = repository.trimmingCharacters(in: CharacterSet(charactersIn: "/ "))
        name = value("CFBundleDisplayName") ?? value("CFBundleName") ?? Self.repositoryName(repository)
        version = value("CFBundleShortVersionString") ?? "dev"
        build = value("CFBundleVersion") ?? "—"
        commit = value("CodaGitCommit").flatMap {
            $0.caseInsensitiveCompare("unknown") == .orderedSame ? nil : $0
        }
        developer = value("CodaDeveloperName") ?? Self.repositoryOwner(repository)
    }

    /// Owner/repo path segments, percent-encoded: a repository string
    /// with spaces or reserved characters must not silently produce
    /// a nil (or worse, a different) URL.
    private var repositoryPath: String? {
        let parts = repository.split(separator: "/", omittingEmptySubsequences: false)
        guard parts.count == 2, parts.allSatisfy({ !$0.isEmpty }) else { return nil }
        return parts.map {
            $0.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? String($0)
        }.joined(separator: "/")
    }

    var repositoryURL: URL? {
        repositoryPath.flatMap { URL(string: "https://github.com/\($0)") }
    }
    var issuesURL: URL? { repositoryURL?.appendingPathComponent("issues") }
    var releasesURL: URL? { repositoryURL?.appendingPathComponent("releases") }
    /// The project site is the repository's GitHub Pages address.
    var websiteURL: URL? { Self.pagesURL(for: repository) }

    func fileURL(_ path: String) -> URL? {
        guard let repositoryPath else { return nil }
        let encoded = path.split(separator: "/").map {
            $0.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? String($0)
        }.joined(separator: "/")
        return URL(string: "https://github.com/\(repositoryPath)/blob/main/\(encoded)")
    }

    static func pagesURL(for repository: String) -> URL? {
        let parts = repository.split(separator: "/", omittingEmptySubsequences: false)
        guard parts.count == 2, parts.allSatisfy({ !$0.isEmpty }) else { return nil }
        let owner = parts[0].lowercased()
            .addingPercentEncoding(withAllowedCharacters: .urlHostAllowed) ?? String(parts[0])
        let repo = parts[1]
            .addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? String(parts[1])
        return URL(string: "https://\(owner).github.io/\(repo)/")
    }

    /// `host/path` without scheme or trailing slash, for compact display.
    static func displayAddress(_ url: URL) -> String {
        var text = (url.host ?? "") + url.path
        while text.hasSuffix("/") { text.removeLast() }
        return text
    }

    private static func repositoryOwner(_ repository: String) -> String {
        repository.split(separator: "/").first.map(String.init) ?? repository
    }

    private static func repositoryName(_ repository: String) -> String {
        repository.split(separator: "/").last.map(String.init) ?? repository
    }
}

/// Bundled legal texts. Packaged apps copy them into the bundle; a bare
/// `swift run` has none, so callers fall back to the repository copy.
enum BundledLegalDocument: String, CaseIterable, Identifiable {
    case license = "LICENSE"
    case copying = "COPYING"
    case thirdPartyNotices = "ThirdPartyNotices/README.md"

    var id: String { rawValue }

    var bundleURL: URL? {
        let parts = rawValue.split(separator: "/").map(String.init)
        guard let first = parts.first, let url = Bundle.main.url(forResource: first, withExtension: nil) else { return nil }
        let full = parts.dropFirst().reduce(url) { $0.appendingPathComponent($1) }
        return FileManager.default.fileExists(atPath: full.path) ? full : nil
    }

    var text: String? { bundleURL.flatMap { try? String(contentsOf: $0, encoding: .utf8) } }
}

struct ThirdPartyNoticeEntry: Equatable {
    let name: String
    let url: URL?
    let license: String?
}

struct ThirdPartyNoticeGroup: Equatable {
    let title: String
    let entries: [ThirdPartyNoticeEntry]
}

/// Reads the project tables in `ThirdPartyNotices/README.md`, so the in-app
/// acknowledgements never drift from the maintained index.
enum ThirdPartyNotices {
    static func parse(_ markdown: String) -> [ThirdPartyNoticeGroup] {
        var groups: [ThirdPartyNoticeGroup] = []
        var title: String?
        var entries: [ThirdPartyNoticeEntry] = []
        var licenseColumn: Int?
        var sawHeader = false

        func flush() {
            if let title, !entries.isEmpty { groups.append(.init(title: title, entries: entries)) }
            entries = []
            licenseColumn = nil
            sawHeader = false
        }

        for raw in markdown.components(separatedBy: .newlines) {
            let line = raw.trimmingCharacters(in: .whitespaces)
            if line.hasPrefix("## ") || line.hasPrefix("### ") {
                // A ### sub-table used to merge into the previous
                // group, with its header row parsed as an entry.
                flush()
                title = stripNumbering(String(line.drop(while: { $0 == "#" || $0 == " " })))
                continue
            }
            guard title != nil, line.hasPrefix("|") else { continue }
            let cells = splitRow(line)
            if !sawHeader {
                sawHeader = true
                licenseColumn = cells.firstIndex {
                    $0.replacingOccurrences(of: "*", with: "")
                        .trimmingCharacters(in: .whitespaces) == "许可证"
                }
                continue
            }
            if cells.allSatisfy({ $0.allSatisfy { $0 == "-" || $0 == ":" || $0 == " " } }) { continue }
            guard let first = cells.first, !first.isEmpty else { continue }
            let link = firstLink(in: first)
            let name = link?.text ?? stripLinks(first)
            let license = licenseColumn.flatMap { $0 < cells.count ? cleanLicense(cells[$0]) : nil }
            entries.append(.init(name: name, url: link?.url, license: license))
        }
        flush()
        return groups
    }

    private static func splitRow(_ line: String) -> [String] {
        var body = Substring(line)
        if body.hasPrefix("|") { body = body.dropFirst() }
        if body.hasSuffix("|"), !body.hasSuffix("\\|") { body = body.dropLast() }
        // An escaped pipe is cell content, not a separator.
        var cells: [String] = []
        var current = ""
        var escaped = false
        for character in body {
            if escaped {
                current.append(character == "|" ? "|" : "\\\(character)")
                escaped = false
            } else if character == "\\" {
                escaped = true
            } else if character == "|" {
                cells.append(current)
                current = ""
            } else {
                current.append(character)
            }
        }
        if escaped { current.append("\\") }
        cells.append(current)
        return cells.map { $0.trimmingCharacters(in: .whitespaces) }
    }

    private static func stripNumbering(_ heading: String) -> String {
        guard let dot = heading.firstIndex(of: "."), heading[..<dot].allSatisfy(\.isNumber) else { return heading }
        return heading[heading.index(after: dot)...].trimmingCharacters(in: .whitespaces)
    }

    private static let linkPattern = try! NSRegularExpression(pattern: #"\[([^\]]+)\]\(([^)]+)\)"#)

    private static func firstLink(in text: String) -> (text: String, url: URL?)? {
        let ns = text as NSString
        guard let match = linkPattern.firstMatch(in: text, range: NSRange(location: 0, length: ns.length)) else { return nil }
        // A link title (`[x](url "title")`) is not part of the URL,
        // and only real http(s) targets become tappable rows.
        let target = ns.substring(with: match.range(at: 2))
            .split(separator: " ").first.map(String.init) ?? ""
        let url = (target.hasPrefix("https://") || target.hasPrefix("http://"))
            ? URL(string: target) : nil
        return (ns.substring(with: match.range(at: 1)), url)
    }

    private static func stripLinks(_ text: String) -> String {
        let ns = text as NSString
        return linkPattern.stringByReplacingMatches(in: text, range: NSRange(location: 0, length: ns.length), withTemplate: "$1")
            .replacingOccurrences(of: "`", with: "")
    }

    private static func cleanLicense(_ cell: String) -> String? {
        var text = stripLinks(cell)
        // "(MIT OR Apache-2.0)" starts with the parenthesis: cutting
        // there erased the whole license. Only a parenthetical that
        // follows actual text is a footnote.
        if let cut = text.firstIndex(where: { $0 == "（" || $0 == "(" }), cut != text.startIndex {
            text = String(text[..<cut])
        }
        text = text.trimmingCharacters(in: .whitespaces)
        if text.isEmpty || text == "—" || text == "-" || text.hasPrefix("见") { return nil }
        return text
    }
}
