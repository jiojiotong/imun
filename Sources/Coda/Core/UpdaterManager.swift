#if os(macOS)
import Combine
import Sparkle
import SwiftUI

/// Wraps Sparkle's standard updater so SwiftUI menus can observe its state.
@MainActor
final class UpdaterManager: ObservableObject {
    static let shared = UpdaterManager()

    @Published private(set) var canCheckForUpdates = false
    /// False when the bundle carries no usable Sparkle feed/key:
    /// the About page says so instead of leaving a dead button.
    let isConfigured: Bool

    private let controller: SPUStandardUpdaterController?

    private init() {
        // An empty or unexpanded-placeholder feed URL used to pass
        // the nil check and hand Sparkle a broken configuration.
        func usable(_ key: String) -> String? {
            guard let value = Bundle.main.object(forInfoDictionaryKey: key) as? String else {
                return nil
            }
            let trimmed = value.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !trimmed.isEmpty,
                  !(trimmed.hasPrefix("$(") && trimmed.hasSuffix(")")) else { return nil }
            return trimmed
        }
        guard usable("SUPublicEDKey") != nil,
              let feed = usable("SUFeedURL"),
              let feedURL = URL(string: feed), feedURL.scheme == "https" else {
            controller = nil
            isConfigured = false
            return
        }
        isConfigured = true
        let controller = SPUStandardUpdaterController(
            startingUpdater: true,
            updaterDelegate: nil,
            userDriverDelegate: nil
        )
        self.controller = controller
        controller.updater.publisher(for: \.canCheckForUpdates)
            .receive(on: DispatchQueue.main)
            .assign(to: &$canCheckForUpdates)
        controller.updater.automaticallyChecksForUpdates = SettingsManager.shared.autoCheckUpdates
    }

    /// Toggle Sparkle's scheduled update checks (#42).
    func setAutomaticChecks(_ enabled: Bool) {
        controller?.updater.automaticallyChecksForUpdates = enabled
    }

    func checkForUpdates() {
        controller?.checkForUpdates(nil)
    }
}

struct CheckForUpdatesButton: View {
    @ObservedObject private var updater = UpdaterManager.shared

    var body: some View {
        Button("检查更新…") {
            updater.checkForUpdates()
        }
        .disabled(!updater.canCheckForUpdates)
    }
}
#else
import SwiftUI

struct CheckForUpdatesButton: View {
    var body: some View {
        EmptyView()
    }
}
#endif
