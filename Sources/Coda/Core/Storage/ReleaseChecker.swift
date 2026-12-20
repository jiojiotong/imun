import Foundation

/// Looks up the latest GitHub release. iOS has no Sparkle, so Settings
/// offers a manual check that links to the release page for re-sideloading.
enum ReleaseChecker {
    enum UpdateError: LocalizedError {
        case noRelease
        case rateLimited
        var errorDescription: String? {
            switch self {
            case .noRelease: "imun 暂无已发布版本，请稍后再检查更新。"
            case .rateLimited: "检查更新太频繁（GitHub 限流），请稍后再试。"
            }
        }
    }

    struct Release {
        let version: String
        /// The release page (fallback download link).
        let url: URL
        /// Direct download URL of the iOS IPA asset, when present.
        let ipaURL: URL?
    }

    static var currentVersion: String {
        Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String ?? "0"
    }

    static func latest() async throws -> Release {
        var request = URLRequest(url: URL(string: "https://api.github.com/repos/\(CodaIdentity.releaseRepository)/releases/latest")!)
        request.setValue("application/vnd.github+json", forHTTPHeaderField: "Accept")
        request.timeoutInterval = 15
        let (data, response) = try await URLSession.shared.data(for: request)
        return try parseLatest(data: data, response: response)
    }

    static func parseLatest(data: Data, response: URLResponse) throws -> Release {
        guard let http = response as? HTTPURLResponse else { throw URLError(.badServerResponse) }
        if http.statusCode == 404 { throw UpdateError.noRelease }
        if http.statusCode == 403 || http.statusCode == 429 { throw UpdateError.rateLimited }
        guard (200..<300).contains(http.statusCode) else { throw URLError(.badServerResponse) }
        guard let obj = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              let tag = obj["tag_name"] as? String,
              let html = obj["html_url"] as? String, let url = URL(string: html),
              url.scheme == "https"
        else { throw NeteaseAPIError.decoding("release") }
        // /releases/latest should not return these, but a draft or
        // prerelease must never be offered as an update.
        if (obj["draft"] as? Bool) == true || (obj["prerelease"] as? Bool) == true {
            throw UpdateError.noRelease
        }
        let assets = obj["assets"] as? [[String: Any]] ?? []
        // Prefer the phone IPA: a release carrying several .ipa
        // assets (tvOS, debug, unsigned) must not hand the first
        // one in API order to the installer.
        let ipas = assets.filter {
            ($0["name"] as? String)?.lowercased().hasSuffix(".ipa") == true
        }
        // No phone IPA among the assets means no direct install:
        // falling back to a tvOS/debug/unsigned asset handed the
        // wrong binary to TrollStore instead of the release page.
        let ipa = ipas.first {
            let name = ($0["name"] as? String)?.lowercased() ?? ""
            return !name.contains("tvos") && !name.contains("debug")
                && !name.contains("unsigned") && !name.contains("macos")
        }
        let ipaURL = (ipa?["browser_download_url"] as? String)
            .flatMap(URL.init)
            .flatMap { $0.scheme == "https" ? $0 : nil }
        return Release(version: normalizedVersion(tag), url: url, ipaURL: ipaURL)
    }

    /// "v1.2.3", "V1.2.3" and " 1.2.3 " are the same version.
    static func normalizedVersion(_ raw: String) -> String {
        var text = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        if text.first == "v" || text.first == "V" { text.removeFirst() }
        return text.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    /// True when `remote` is newer than `local` (numeric dotted compare).
    /// Prerelease/build suffixes do not raise a version: "2.0.0-beta.1"
    /// is not newer than the "2.0.0" release, and "1.0.0+42" equals
    /// "1.0.0". A placeholder local version counts as 0.
    static func isNewer(_ remote: String, than local: String) -> Bool {
        func components(_ raw: String) -> [Int] {
            let core = normalizedVersion(raw)
                .split(whereSeparator: { $0 == "-" || $0 == "+" })
                .first.map(String.init) ?? ""
            return core.split(separator: ".").map {
                Int($0.trimmingCharacters(in: .whitespaces)) ?? 0
            }
        }
        let a = components(remote)
        let b = components(local)
        for i in 0..<max(a.count, b.count) {
            let x = i < a.count ? a[i] : 0
            let y = i < b.count ? b[i] : 0
            if x != y { return x > y }
        }
        return false
    }
}
