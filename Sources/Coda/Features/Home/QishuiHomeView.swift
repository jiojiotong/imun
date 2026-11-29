import SwiftUI

struct QishuiHomeView: View {
    @EnvironmentObject private var account: AccountStore
    @Environment(\.colorScheme) private var colorScheme
    @Environment(\.openDestination) private var openDestination
    @StateObject private var modePlayer = ImunModePlayer()
    @ObservedObject private var settings = SettingsManager.shared
    @StateObject private var charts = HomeViewModel.qishui
    @ObservedObject private var discovery = HomeDiscoveryModel.shared
    private let layout = PhonePageLayout()

    var body: some View {
        ScenePreservingScrollView {
            LazyVStack(alignment: .leading, spacing: HomeLayout.sectionSpacing) {
                listeningModes
                HomeToplistsSection(model: charts, contentInset: layout.contentInset)
                HomeDiscoverySections(model: discovery, songRows: false)
                PlayerClearanceSpacer()
            }
            .pageHeaderTopPadding(layout.contentInset)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .background(Theme.LikedMusic.background(colorScheme))
        .appRootNavigationTitle(String(localized: "推荐"))
        .panelRefresh(key: "qishuiHome") { force in
            #if os(macOS)
            // The restored account is published before its library finishes.
            // PanelRefresh restarts when the scope becomes available.
            guard account.offlineScope != nil else { return }
            #endif
            async let rankings: Void = charts.load(loggedIn: account.isLoggedIn, force: force)
            await discovery.load(loggedIn: account.isLoggedIn, force: force)
            _ = await rankings
        }
        .alert("还没导入音源", isPresented: $modePlayer.showsNoSourceAlert) {
            Button("去导入音源") {
                openDestination(.sidebar(.settings))
            }
            Button("取消", role: .cancel) {}
        } message: {
            Text("imun 的歌都来自音乐源，先去设置 → 自定义音源导入并开启推荐音源。")
        }
    }

    /// The mode list is local and static (see `ImunMode`): no account, no
    /// server call. Tapping a tile searches the custom sources and plays
    /// the results; the grid below owns the pending/selected state.
    private var listeningModes: some View {
        VStack(alignment: .leading, spacing: HomeLayout.headerSpacing) {
            Picker("", selection: $settings.sourceQualityPreference) {
                Text(String(localized: "无损")).tag(SourceQualityPreference.lossless)
                Text(String(localized: "普通")).tag(SourceQualityPreference.standard)
            }
            .pickerStyle(.segmented)
            ImunModeGrid(player: modePlayer)
        }
        .padding(.horizontal, layout.contentInset)
    }
}

/// The listening-mode tiles. Kept apart from the page so playback state
/// changes re-render only this grid. The mode player owns the pending and
/// selected mode; the tiles only render it.
private struct ImunModeGrid: View {
    @ObservedObject var player: ImunModePlayer

    var body: some View {
        ListeningModeGrid {
            ForEach(ImunMode.all) { mode in
                ListeningModeTile(title: mode.title, icon: Image(systemName: mode.icon),
                                  isSelected: mode.id == player.playingModeID,
                                  isPending: mode.id == player.pendingModeID) {
                    player.play(mode)
                }
            }
        }
    }
}
