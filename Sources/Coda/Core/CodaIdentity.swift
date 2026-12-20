import Foundation

/// All persistent state is scoped to an installation's product identity.
/// Unit-test executables do not carry our Info.plist, so they use the release namespace.
enum CodaIdentity {
    static let releaseBundleIdentifier = "top.anyther.imun"
    static let developmentBundleIdentifier = releaseBundleIdentifier + ".dev"

    static func namespace(for bundleIdentifier: String?) -> String {
        bundleIdentifier == developmentBundleIdentifier ? developmentBundleIdentifier : releaseBundleIdentifier
    }

    static var namespace: String { namespace(for: Bundle.main.bundleIdentifier) }
    static var syncDirectoryName: String { namespace == developmentBundleIdentifier ? "imun Dev" : "imun" }
    static func keychainService(_ purpose: String) -> String { namespace + "." + purpose }
    static var releaseRepository: String {
        // An unexpanded "$(CODA_REPOSITORY)" placeholder (or any
        // non owner/repo value) must not become the About page's
        // developer name and a dead set of links.
        let raw = (Bundle.main.object(forInfoDictionaryKey: "CodaReleaseRepository") as? String)?
            .trimmingCharacters(in: CharacterSet(charactersIn: "/ \t\n")) ?? ""
        let parts = raw.split(separator: "/", omittingEmptySubsequences: false)
        guard parts.count == 2, parts.allSatisfy({ !$0.isEmpty && !$0.contains(where: { $0 == "$" }) }) else {
            return "jiojiotong/imun"
        }
        return raw
    }
}
