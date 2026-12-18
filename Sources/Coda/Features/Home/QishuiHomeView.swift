import Foundation
import SwiftUI

@MainActor
final class QishuiScenePlayer: ObservableObject {
    @Published private(set) var scenes: [QishuiListeningScene] = QishuiListeningScene.preferences
    @Published private(set) var pendingMode: String?
    @Published private(set) var playingMode: String?
    @Published private(set) var loadingScenes = false
    @Published var showsNoSourceAlert = false

    private var task: Task<Void, Never>?
    private var requestID = UUID()

    deinit { task?.cancel() }

    func load(loggedIn: Bool, force: Bool = false) async {
        guard loggedIn, (force || scenes.count == QishuiListeningScene.preferences.count) else { return }
        loadingScenes = true
        defer { loadingScenes = false }
        do {
            let result = try await QishuiMusicAPI.shared.listeningScenes()
            guard !Task.isCancelled else { return }
            scenes = result
        } catch {
            // Keep the three local fallback scenes when the feed-mode endpoint
            // is temporarily unavailable; a retry refreshes the dynamic list.
        }
    }

    func play(_ scene: QishuiListeningScene) {
        task?.cancel()
        requestID = UUID()
        let request = requestID
        // Playback resolves on the server for the signed-in
        // account; without a session there is nothing to play with.
        guard ImunServerAPI.shared.isLoggedIn else {
            showsNoSourceAlert = true
            return
        }
        pendingMode = scene.mode
        playingMode = nil
        let current = PlayerService.shared.currentTrack
        let played = QishuiPlayedMedia(track: current, position: PlayerService.shared.progress)
        task = Task { [weak self] in
            guard let self else { return }
            defer { if requestID == request, pendingMode == scene.mode { pendingMode = nil } }
            do {
                let api = QishuiMusicAPI.shared
                let state = api.feedState(.scene(scene))
                let page = try await api.feedPage(state, played: played.map { [$0] } ?? [])
                try Task.checkCancellation()
                guard requestID == request else { return }
                let tracks = try PlatformMusicAPI.shared.tracks(page.songs)
                guard !tracks.isEmpty else {
                    ToastCenter.shared.show(String(localized: "此场景暂无推荐歌曲"))
                    return
                }
                PlayerService.shared.play(tracks: tracks,
                                          source: .qishuiFeed(page.state, playlistID: nil))
                playingMode = scene.mode
            } catch is CancellationError {
                return
            } catch let error as URLError where error.code == .cancelled {
                return
            } catch {
                guard requestID == request else { return }
                ToastCenter.shared.show(String(localized: "推荐加载失败：\(error.localizedDescription)"))
            }
        }
    }
}

struct QishuiHomeView: View {
    @EnvironmentObject private var account: AccountStore
    @Environment(\.colorScheme) private var colorScheme
    @Environment(\.openDestination) private var openDestination
    @StateObject private var scenePlayer = QishuiScenePlayer()
    @StateObject private var charts = HomeViewModel.qishui
    @ObservedObject private var discovery = HomeDiscoveryModel.shared
    private let layout = PhonePageLayout()

    var body: some View {
        ScenePreservingScrollView {
            LazyVStack(alignment: .leading, spacing: HomeLayout.sectionSpacing) {
                listeningModes
                HomeToplistsSection(model: charts, contentInset: layout.contentInset)
                HomeDiscoverySections(model: discovery, songRows: false)
                NeteaseRecommendationShelf(cardWidth: HomeLayout.coverSize)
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
            async let scenes: Void = scenePlayer.load(loggedIn: account.isLoggedIn, force: true)
            await discovery.load(loggedIn: account.isLoggedIn, force: force)
            _ = await (rankings, scenes)
        }
        .task(id: account.offlineScope) {
            await scenePlayer.load(loggedIn: account.isLoggedIn, force: true)
        }
        .alert("还没有登录", isPresented: $scenePlayer.showsNoSourceAlert) {
            Button("去设置") {
                openDestination(.sidebar(.settings))
            }
            Button("取消", role: .cancel) {}
        } message: {
            Text("imun 的歌由服务器解析播放，音源只在服务器上管理。在设置里登录 imun 账号后即可播放；服务器暂无音源时，在管理后台导入。")
        }
    }

    /// These are the server-provided listening scenes from the same feed
    /// endpoint used by the Douyin/Qishui client. Their songs are catalog
    /// data; playback resolves through the imun server.
    private var listeningModes: some View {
        VStack(alignment: .leading, spacing: HomeLayout.headerSpacing) {
            if scenePlayer.loadingScenes && scenePlayer.scenes.isEmpty {
                ProgressView().frame(maxWidth: .infinity, minHeight: 120)
            } else {
                ListeningModeGrid {
                    ForEach(scenePlayer.scenes) { scene in
                        ListeningModeTile(title: scene.title,
                                          icon: ListeningModeIcons.image(for: scene.mode),
                                          isSelected: scene.mode == scenePlayer.playingMode,
                                          isPending: scene.mode == scenePlayer.pendingMode) {
                            scenePlayer.play(scene)
                        }
                    }
                }
            }
        }
        .padding(.horizontal, layout.contentInset)
    }
}
