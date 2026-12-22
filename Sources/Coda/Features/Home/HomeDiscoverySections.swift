import SwiftUI

struct HomeDiscoverySections: View {
    @ObservedObject var model: HomeDiscoveryModel
    /// Song-row slots sit above the toplists; playlist and radio shelves stay below.
    let songRows: Bool
    var cardWidth: CGFloat = HomeLayout.coverSize

    // HomeView 在手机上传紧凑卡宽（按屏宽算，上限 76pt），一行 4 列；其它 178pt
    @EnvironmentObject private var account: AccountStore
    @Environment(\.openDestination) private var openDestination

    var body: some View {
        ForEach(visibleSlots, id: \.self) { slot in
            VStack(alignment: .leading, spacing: 0) {
                SectionHeader(title: LocalizedStringKey(slot.title), action: {
                    openDestination(.homeRecommendation(.discovery(slot)))
                })
                    .tvFocusLift()
                    .frame(maxWidth: .infinity, minHeight: HomeLayout.headerHeight, alignment: .leading)
                    .padding(.bottom, HomeLayout.headerSpacing)
                    .padding(.horizontal, TVLayout.contentInset)

                if !account.isLoggedIn, slot.requiresLogin(on: account.provider) {
                    HomeLoginPrompt(message: String(localized: "「\(slot.title)」为个性化内容，需登录后查看"))
                        .padding(.horizontal, TVLayout.contentInset)
                } else if model.loadingSlots.contains(slot) {
                    if slot == .radios {
                        ProgressView()
                            .frame(maxWidth: .infinity, minHeight: 120)
                            .accessibilityLabel("正在加载电台")
                    } else {
                        MusicLibraryLoadingView(rowsPerColumn: 3, scrollsHorizontally: true,
                                                showsHorizontalPanel: false,
                                                horizontalInset: Theme.Layout.trackListInset,
                                        fixedColumnWidth: Theme.Layout.homeSongColumnWidth)
                    }
                } else if let content = model.contents[slot], !content.isEmpty {
                    contentView(content, slot: slot)
                } else if !model.failedSlots.contains(slot) {
                    Text("暂无内容")
                        .foregroundStyle(.secondary)
                        .frame(maxWidth: .infinity, minHeight: 120)
                }

                if model.failedSlots.contains(slot), account.isLoggedIn || !slot.requiresLogin(on: account.provider) {
                    HStack(spacing: Theme.Spacing.control) {
                        Text("推荐加载失败，请重试").foregroundStyle(.secondary)
                        Button("重试") {
                            Task { await model.load(loggedIn: account.isLoggedIn, force: true) }
                        }
                        .tvFocusLift()
                        .frame(minHeight: 44)
                    }
                    .font(Theme.Typography.secondary)
                    .frame(maxWidth: .infinity, minHeight: 64)
                }
            }
            .accessibilityIdentifier("homeDiscovery-\(slot.rawValue)")
        }
    }

    /// Bodian's module list varies by account; hide the modules it did not send.
    private var visibleSlots: [HomeDiscoverySlot] {
        account.provider.homeDiscoverySlots.filter { slot in
            guard slot.showsSongRows == songRows else { return false }
            guard account.provider == .bodian, !model.loadingSlots.contains(slot), !model.failedSlots.contains(slot) else { return true }
            if !account.isLoggedIn, slot.requiresLogin(on: account.provider) { return true }
            return model.contents[slot].map { !$0.isEmpty } ?? false
        }
    }

    @ViewBuilder
    private func contentView(_ content: HomeDiscoveryContent, slot: HomeDiscoverySlot) -> some View {
        switch content {
        case .songs(let songs):
            Rectangle()
                .fill(Color.primary.opacity(0.08))
                .frame(height: 0.5)
                .padding(.bottom, Theme.Spacing.control)
                .padding(.horizontal, TVLayout.contentInset)
            MusicTrackPanel(tracks: songs, scrollsHorizontally: true,
                            horizontalRowLimit: 3, horizontalInset: Theme.Layout.trackListInset, fixedColumnWidth: TVLayout.songColumnWidth,
                            showsHorizontalPanel: false, showsRowSeparators: false)
                .tvFocusSection()
        case .playlists(let playlists):
            if slot == .radios {
                CompactPlaylistShelf(playlists: playlists,
                                     subtitle: { playlist in
                                         playlist.copywriter ?? playlist.creator?.nickname
                                     }) { playlist in
                    Task { await play(playlist) }
                }
            } else {
                HomeCoverShelf(items: playlists, cardWidth: cardWidth) { playlist in
                    playlistCard(playlist, size: cardWidth)
                }
            }
        }
    }

    private func playlistCard(_ playlist: PlaylistSummary, subtitle: String? = nil,
                              size: CGFloat = Theme.Layout.cardSize) -> some View {
        NavigationLink(value: Destination.playlist(playlist.id)) {
            PlaylistCoverCard(playlist: playlist, subtitle: subtitle, size: size,
                              cornerRadius: HomeLayout.coverCornerRadius) {
                Task { await play(playlist) }
            }
        }
        .buttonStyle(.interactiveCard)
        .tvFocusLift()
    }

    private func play(_ playlist: PlaylistSummary) async {
        do {
            let detail = try await NeteaseAPI.playlistDetail(id: playlist.id)
            var tracks = detail.playlist.tracks
            if tracks.isEmpty {
                tracks = try await NeteaseAPI.songDetails(ids: Array(detail.playlist.trackIds.prefix(500).map(\.id))).songs
            }
            guard !Task.isCancelled else { return }
            guard !tracks.isEmpty else {
                ToastCenter.shared.show(String(localized: "歌单暂无可播放歌曲"))
                return
            }
            PlayerService.shared.play(tracks: tracks, source: .playlist(playlist.id),
                                      context: .playlist(id: playlist.id, name: playlist.name))
        } catch {
            ToastCenter.shared.show(error.localizedDescription)
        }
    }
}
