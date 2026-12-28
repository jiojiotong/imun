import SwiftUI

#if os(tvOS)
/// tvOS 独立壳：顶部标签栏 + 全宽内容 + 底部预留高度的播放条。
/// 不再套 iPad 浮动侧边栏（浮层盖标题/行、焦点靠猜）。
/// 数据与播放复用现有页面，只换导航与焦点结构：
/// - 焦点上移进标签栏，左右选标签，确定切换，下移回内容；
/// - 每标签独立 NavigationStack，Menu 逐层返回；
/// - 播放条用 safeAreaInset 预留高度，列表最后一行不被压住，
///   焦点下移到底才进入播放条。
struct TVMainWindow: View {
    @Binding var showLogin: Bool
    @EnvironmentObject private var player: PlayerService
    @EnvironmentObject private var account: AccountStore

    enum TVTab: String, CaseIterable, Hashable {
        case home = "推荐"
        case explore = "探索"
        case library = "我的"
        case downloaded = "已下载"
        case settings = "设置"
    }

    @State private var selected: TVTab = .home
    @State private var homePath: [Destination] = []
    @State private var explorePath: [Destination] = []
    @State private var libraryPath: [Destination] = []
    @State private var downloadedPath: [Destination] = []
    @State private var settingsPath: [Destination] = []
    @State private var exploreFocusRequested = false

    var body: some View {
        VStack(spacing: 0) {
            topBar
            Divider().overlay(Theme.Mono.hairline(.light))
            content
        }
        .background(Theme.Mono.background(.light).ignoresSafeArea())
        .preferredColorScheme(.light)
        .environment(\.iPadChrome, .native)
        .environment(\.openDestination, openDestination)
        .safeAreaInset(edge: .bottom, spacing: 0) {
            if player.hasCurrentTrack {
                TVPlayerBar()
                    .padding(.horizontal, 48)
                    .padding(.top, 12)
                    .padding(.bottom, 20)
                    .background(Theme.Mono.background(.light))
            }
        }
    }

    // MARK: 顶部标签栏

    private var topBar: some View {
        HStack(spacing: 36) {
            Text("imun")
                .font(.system(size: 40, weight: .bold))
                .foregroundStyle(.primary)
            Spacer()
            ForEach(TVTab.allCases, id: \.self) { tab in
                TVTabButton(title: tab.rawValue, isSelected: selected == tab) {
                    selected = tab
                    if tab == .explore {
                        // 切到探索默认聚焦搜索框（等页面启用后再请求）
                        DispatchQueue.main.async { exploreFocusRequested = true }
                    }
                }
            }
            Spacer()
            // 与左侧 logo 等宽占位，标签保持居中
            Text("imun").font(.system(size: 40, weight: .bold)).opacity(0)
        }
        .padding(.horizontal, 64)
        .padding(.vertical, 22)
        .focusSection()
    }

    // MARK: 内容（每标签独立栈，保活但非选中不可聚焦）

    private var content: some View {
        ZStack {
            page(.home) {
                NavigationStack(path: $homePath) { HomeView().appDestinations() }
            }
            page(.explore) {
                NavigationStack(path: $explorePath) { SearchView(query: "", focusRequested: $exploreFocusRequested).id(account.sessionRevision).appDestinations() }
            }
            page(.library) {
                NavigationStack(path: $libraryPath) {
                    LibraryView(showLogin: $showLogin).appDestinations()
                }
            }
            page(.downloaded) {
                NavigationStack(path: $downloadedPath) { DownloadedMusicView().appDestinations() }
            }
            page(.settings) {
                NavigationStack(path: $settingsPath) { SettingsView().appDestinations() }
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .toolbar(.hidden, for: .navigationBar)
    }

    @ViewBuilder
    private func page<Content: View>(_ tab: TVTab,
                                     @ViewBuilder _ content: () -> Content) -> some View {
        content()
            .opacity(selected == tab ? 1 : 0)
            .disabled(selected != tab)
            .zIndex(selected == tab ? 1 : 0)
    }

    private func pathBinding(for tab: TVTab) -> Binding<[Destination]> {
        switch tab {
        case .home: return $homePath
        case .explore: return $explorePath
        case .library: return $libraryPath
        case .downloaded: return $downloadedPath
        case .settings: return $settingsPath
        }
    }

    private func openDestination(_ destination: Destination) {
        player.showNowPlaying = false
        // 侧边栏式路由映射到标签，不再 push 一个盖内容的页面
        if case .sidebar(let item) = destination {
            switch item {
            case .home: selected = .home; return
            case .search: selected = .explore; return
            case .account, .likedSongs, .collections, .cloud, .recents, .daily:
                selected = .library
            case .downloaded: selected = .downloaded; return
            case .settings: selected = .settings; return
            case .fm, .playlist:
                break
            }
            if case .playlist(let id) = item {
                append(.playlist(id)); return
            }
            append(destination); return
        }
        if destination == .downloaded { selected = .downloaded; return }
        append(destination)
    }

    private func append(_ destination: Destination) {
        let binding = pathBinding(for: selected)
        var path = binding.wrappedValue
        path.appendIfNotCurrent(destination)
        binding.wrappedValue = path
    }
}

private struct TVTabButton: View {
    let title: String
    let isSelected: Bool
    let action: () -> Void
    @Environment(\.isFocused) private var isFocused

    var body: some View {
        Button(action: action) {
            Text(title)
                .font(.system(size: 30, weight: isSelected ? .bold : .regular))
                .foregroundStyle(isSelected ? Color.white : Color.primary.opacity(0.55))
                .padding(.horizontal, 30)
                .padding(.vertical, 12)
                .background(isSelected ? Theme.accentDeep : Color.clear, in: Capsule())
                .overlay {
                    Capsule().strokeBorder(Color.primary, lineWidth: isFocused ? 4 : 0)
                }
                .scaleEffect(isFocused ? 1.06 : 1)
                .contentShape(Capsule())
        }
        .buttonStyle(.plain)
        .accessibilityAddTraits(isSelected ? .isSelected : [])
    }
}

/// 浏览页底部播放条：封面+歌名（确定开播放页）、上一首/播放/下一首、
/// 进度。高度由 safeAreaInset 预留，不与列表重叠。
private struct TVPlayerBar: View {
    @EnvironmentObject private var player: PlayerService

    var body: some View {
        HStack(spacing: 28) {
            Button { player.showNowPlaying = true } label: {
                HStack(spacing: 18) {
                    CachedAsyncImage(url: player.currentTrack?.album.picUrl?.resizedImageURL(128))
                        .frame(width: 64, height: 64)
                        .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
                    VStack(alignment: .leading, spacing: 2) {
                        Text(player.currentTrack?.name ?? "未在播放")
                            .font(.system(size: 26, weight: .semibold))
                            .foregroundStyle(.primary).lineLimit(1)
                        Text(player.currentTrack?.artistNames ?? "imun")
                            .font(.system(size: 22))
                            .foregroundStyle(.secondary).lineLimit(1)
                    }
                }
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .tvFocusLift()
            .accessibilityLabel("打开正在播放")

            Spacer()

            barButton("backward.fill", label: "上一首", action: player.previous)
            barButton(player.isPlaying ? "pause.fill" : "play.fill",
                      label: player.isPlaying ? "暂停" : "播放",
                      action: player.togglePlayPause)
            barButton("forward.fill", label: "下一首", action: player.next)

            Spacer()

            HStack(spacing: 16) {
                Capsule().fill(Color.primary.opacity(0.15))
                    .overlay(alignment: .leading) {
                        Capsule().fill(Color.primary)
                            .frame(width: 420 * progressFraction)
                    }
                    .frame(width: 420, height: 6)
                Text("\(timeText(player.progress)) / \(timeText(player.duration))")
                    .font(.system(size: 22)).foregroundStyle(.secondary)
                    .monospacedDigit()
            }
            .accessibilityHidden(true)
        }
        .padding(.horizontal, 28)
        .padding(.vertical, 14)
        .background(Theme.Mono.surface(.light),
                    in: RoundedRectangle(cornerRadius: 24, style: .continuous))
        .overlay {
            RoundedRectangle(cornerRadius: 24, style: .continuous)
                .strokeBorder(Theme.Mono.hairline(.light), lineWidth: 1)
        }
        .focusSection()
    }

    private var progressFraction: CGFloat {
        guard player.duration > 0 else { return 0 }
        return min(1, max(0, player.progress / player.duration))
    }

    private func timeText(_ seconds: TimeInterval) -> String {
        guard seconds.isFinite, seconds >= 0 else { return "0:00" }
        let total = Int(seconds)
        return "\(total / 60):\(String(format: "%02d", total % 60))"
    }

    private func barButton(_ icon: String, label: String,
                           action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Image(systemName: icon)
                .font(.system(size: 30, weight: .semibold))
                .foregroundStyle(.primary)
                .frame(width: 72, height: 72)
                .contentShape(Circle())
        }
        .buttonStyle(.plain)
        .tvFocusLift()
        .accessibilityLabel(label)
    }
}
#endif
