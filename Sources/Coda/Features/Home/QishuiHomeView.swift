import SwiftUI

struct QishuiHomeView: View {
    @Environment(\.colorScheme) private var colorScheme
    @Environment(\.openDestination) private var openDestination
    @StateObject private var modePlayer = ImunModePlayer()
    private let layout = PhonePageLayout()

    var body: some View {
        ScenePreservingScrollView {
            LazyVStack(alignment: .leading, spacing: HomeLayout.sectionSpacing) {
                listeningModes
                PlayerClearanceSpacer()
            }
            .pageHeaderTopPadding(layout.contentInset)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .background(Theme.LikedMusic.background(colorScheme))
        .appRootNavigationTitle(String(localized: "推荐"))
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
