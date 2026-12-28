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
    /// Tabs built so far. A page is instantiated on first
    /// selection only — building all five up front fired every
    /// page's load tasks (and focus candidates) at launch.
    @State private var visited: Set<TVTab> = [.home]
    @State private var homePath: [Destination] = []
    @State private var explorePath: [Destination] = []
    @State private var libraryPath: [Destination] = []
    @State private var downloadedPath: [Destination] = []
    @State private var settingsPath: [Destination] = []
    @State private var exploreFocusRequested = false
    @Namespace private var topBarFocusNamespace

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
        // Browsing root: the remote's Play/Pause button toggles
        // playback wherever focus sits (the player cover and its
        // panels keep their own handlers while presented).
        .onPlayPauseCommand { player.togglePlayPause() }
        .onAppear { TVDestinationRouter.shared.handler = openDestination }
        .onDisappear { TVDestinationRouter.shared.handler = nil }
        .onChange(of: account.sessionRevision) { _ in
            // Account switch: no stack may keep the previous
            // account's pages. Back to home, other tabs rebuild
            // lazily on next selection.
            homePath = []; explorePath = []; libraryPath = []
            downloadedPath = []; settingsPath = []
            exploreFocusRequested = false
            visited = [.home]
            selected = .home
        }
        .safeAreaInset(edge: .bottom, spacing: 0) {
            if player.hasCurrentTrack {
                TVPlayerBar(onExit: exitFromPlayerBar)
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
                TVTabButton(title: tab.rawValue, isSelected: selected == tab,
                            focusNamespace: topBarFocusNamespace) {
                    if selected == tab {
                        // Reselect pops the tab back to its root.
                        pathBinding(for: tab).wrappedValue = []
                        if tab == .explore { requestExploreFocus() }
                    } else {
                        select(tab)
                        if tab == .explore { requestExploreFocus() }
                    }
                }
            }
            Spacer()
            // 与左侧 logo 等宽占位，标签保持居中
            Text("imun").font(.system(size: 40, weight: .bold)).opacity(0)
                .accessibilityHidden(true)
        }
        .padding(.horizontal, 48)
        .padding(.vertical, 22)
        .focusSection()
        // Scope for the selected tab's prefersDefaultFocus: focus
        // entering the bar lands on the current tab.
        .focusScope(topBarFocusNamespace)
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
        if visited.contains(tab) {
            content()
                .opacity(selected == tab ? 1 : 0)
                .disabled(selected != tab)
                .accessibilityHidden(selected != tab)
                .zIndex(selected == tab ? 1 : 0)
        }
    }

    private func select(_ tab: TVTab) {
        visited.insert(tab)
        selected = tab
    }

    /// Ask the explore page to focus its search field once it is
    /// the visible page (next runloop, after selection lands).
    /// Root only: with a page pushed on the explore stack the
    /// search field sits under it, and focusing it would strand
    /// the remote on an invisible field.
    private func requestExploreFocus() {
        DispatchQueue.main.async {
            guard explorePath.isEmpty else { return }
            exploreFocusRequested = true
        }
    }

    /// Menu while focus is in the bottom player bar: pop one
    /// level if the current tab is pushed, otherwise swallow —
    /// at a tab root the system would exit the app, which reads
    /// as the bar ejecting the user for pressing Menu.
    private func exitFromPlayerBar() {
        let binding = pathBinding(for: selected)
        if !binding.wrappedValue.isEmpty {
            binding.wrappedValue.removeLast()
        }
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
        // 路由型目标（侧边栏式入口）重置目标标签的栈，而不是在
        // 旧栈上再叠一层：旧栈会让 Menu 退回无关页面、同一页
        // 反复叠加。页面内链接仍走 append 保历史。
        if case .sidebar(let item) = destination {
            switch item {
            case .home:
                route(to: .home, resetting: [])
            case .search:
                route(to: .explore, resetting: [])
                requestExploreFocus()
            case .account, .likedSongs, .collections, .cloud, .recents, .daily:
                route(to: .library, resetting: [destination])
            case .downloaded:
                route(to: .downloaded, resetting: [])
            case .settings:
                route(to: .settings, resetting: [])
            case .fm:
                route(to: .home, resetting: [destination])
            case .playlist(let id):
                route(to: .home, resetting: [.playlist(id)])
            }
            return
        }
        if destination == .downloaded {
            route(to: .downloaded, resetting: [])
            return
        }
        if case .search(let query) = destination,
           query.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            route(to: .explore, resetting: [])
            requestExploreFocus()
            return
        }
        append(destination)
    }

    /// Switch tab and replace its stack in one step (route-type
    /// destinations). Visited first, so a tab built for the first
    /// time already shows the reset stack.
    private func route(to tab: TVTab, resetting path: [Destination]) {
        visited.insert(tab)
        pathBinding(for: tab).wrappedValue = path
        selected = tab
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
    let focusNamespace: Namespace.ID
    let action: () -> Void
    // Bound to the Button below; \.isFocused read in this parent
    // view never fires for a child Button.
    @FocusState private var isFocused: Bool

    var body: some View {
        Button(action: action) {
            Text(title)
                // One weight in both states plus a floor width:
                // bolding only the selected tab resized it and
                // shoved its neighbours sideways on every switch.
                // Selection reads from the filled capsule instead.
                .font(.system(size: 30, weight: .semibold))
                .foregroundStyle(isSelected ? Color.white : Color.primary.opacity(0.78))
                .frame(minWidth: 96)
                .padding(.horizontal, 30)
                .padding(.vertical, 12)
                .background(isSelected ? Theme.accentDeep : Color.clear, in: Capsule())
                .overlay {
                    Capsule().strokeBorder(Color.white.opacity(isFocused ? 1 : 0), lineWidth: 10)
                    Capsule().strokeBorder(Theme.accentDeep.opacity(isFocused ? 1 : 0), lineWidth: 5)
                }
                .scaleEffect(isFocused ? 1.08 : 1)
                .contentShape(Capsule())
        }
        .buttonStyle(.plain)
        .focused($isFocused)
        // Focus entering the top bar lands on the current tab,
        // not whichever tab is geometrically nearest.
        .prefersDefaultFocus(isSelected, in: focusNamespace)
        .accessibilityAddTraits(isSelected ? .isSelected : [])
    }
}

/// 浏览页底部播放条：封面+歌名（确定开播放页）、上一首/播放/下一首、
/// 进度。高度由 safeAreaInset 预留，不与列表重叠。
private struct TVPlayerBar: View {
    var onExit: () -> Void = {}
    @EnvironmentObject private var player: PlayerService
    @Namespace private var barFocusNamespace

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
                    // Fixed title width: long names truncate in
                    // place instead of pushing the transport
                    // controls and progress around per track.
                    .frame(width: 460, alignment: .leading)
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
                      isDefaultFocus: true,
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
        // Entering the bar from the list lands on Play/Pause
        // (preferred default in this scope), not on the cover.
        .focusScope(barFocusNamespace)
        .onExitCommand(perform: onExit)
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
                           isDefaultFocus: Bool = false,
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
        .prefersDefaultFocus(isDefaultFocus, in: barFocusNamespace)
        .accessibilityLabel(label)
    }
}
#endif
