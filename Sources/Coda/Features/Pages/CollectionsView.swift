import SwiftUI

/// 我的收藏 — liked albums and followed artists.
struct CollectionsView: View {
    private enum Tab: String, CaseIterable, Identifiable {
        case albums = "专辑"
        case artists = "歌手"

        var id: String { rawValue }
    }

    private var trackLayout = MusicLibraryTrackLayout()
    @AppStorage("collections.tab") private var tab: Tab = .albums
    @State private var isLoading = true
    /// Account/provider scope the current isLoading=false
    /// belongs to; a switch re-enters the loading state instead
    /// of flashing the new account's empty state, while the
    /// 60-second panel cycle for the same scope does not.
    @State private var loadedScope: String?

    @EnvironmentObject private var account: AccountStore

    var body: some View {
        if ImunServerAPI.isConfigured { ImunLibraryView() }
        else { platformCollections }
    }

    /// The persisted/selected tab may name a collection the
    /// current provider does not support (provider switch while
    /// the page lives): the picker then had no matching segment
    /// while the body kept showing the unsupported tab.
    private func validateTab() {
        if tab == .albums, !account.provider.supports(.collectionAlbums),
           account.provider.supports(.collectionArtists) {
            tab = .artists
        } else if tab == .artists, !account.provider.supports(.collectionArtists),
                  account.provider.supports(.collectionAlbums) {
            tab = .albums
        }
    }

    private var platformCollections: some View {
        ScenePreservingScrollView {
            VStack(alignment: .leading, spacing: Theme.Spacing.section) {
                if isLoading && account.likedAlbums.isEmpty && account.likedArtists.isEmpty {
                    MusicLibraryHeaderSkeleton(collectionHeader: true)
                } else {
                    MusicLibraryHeaderLayout(title: String(localized: "我的收藏"), icon: "heart.fill",
                                             coverURL: account.likedAlbums.first?.picUrl) {
                        Text("我的音乐")
                            .font(Theme.Typography.body.weight(.medium)).foregroundStyle(.secondary)
                    } metadata: {
                        Text("\(account.likedAlbums.count) 张专辑 · \(account.likedArtists.count) 位歌手")
                            .font(Theme.Typography.body).foregroundStyle(.secondary)
                    } actions: {
                        Picker("收藏类型", selection: $tab) {
                            ForEach(Tab.allCases.filter {
                                $0 == .albums ? account.provider.supports(.collectionAlbums)
                                    : account.provider.supports(.collectionArtists)
                            }) { tab in
                                Text(LocalizedStringKey(tab.rawValue)).tag(tab)
                            }
                        }
                        .pickerStyle(.segmented)
                        .labelsHidden()
                        .frame(maxWidth: 240)
                    }

                }

                if isLoading, account.likedAlbums.isEmpty, account.likedArtists.isEmpty {
                    MusicLibraryCardLoadingView(circularCover: tab == .artists)
                } else if let error = account.sublistsError, account.likedAlbums.isEmpty, account.likedArtists.isEmpty {
                    ErrorStateView(message: error) { Task { await account.refreshSublists() } }
                } else if !account.provider.supports(.collectionAlbums),
                          !account.provider.supports(.collectionArtists) {
                    EmptyStateView(icon: "heart.slash", title: "当前平台暂不支持收藏",
                                   subtitle: "切换到其他音乐平台后可查看收藏")
                        .frame(minHeight: 300)
                } else {
                    switch tab {
                    case .albums:
                        if account.likedAlbums.isEmpty {
                            EmptyStateView(icon: "square.stack", title: "还没有收藏专辑")
                                .frame(minHeight: 300)
                        } else {
                            CompactProfileCardShelf(items: account.likedAlbums) { album, width in
                                NavigationLink(value: Destination.album(album.id)) {
                                    CoverCardBody(coverURL: album.picUrl?.resizedImageURL(160),
                                                  title: album.name, subtitle: album.artistName,
                                                  size: width, cornerRadius: 10)
                                }
                                .buttonStyle(.interactiveCard)
                                .tvFocusLift()
                                .accessibilityIdentifier("collectionAlbum-\(album.id)")
                            }
                        }
                    case .artists:
                        if account.likedArtists.isEmpty {
                            EmptyStateView(icon: "music.microphone", title: "还没有关注歌手")
                                .frame(minHeight: 300)
                        } else {
                            CompactProfileCardShelf(items: account.likedArtists) { artist, width in
                                NavigationLink(value: Destination.artist(artist.id)) {
                                    VStack(spacing: 6) {
                                        CachedAsyncImage(url: artist.picUrl?.resizedImageURL(128))
                                            .frame(width: width, height: width)
                                            .clipShape(Circle())
                                        Text(artist.name)
                                            .font(.caption)
                                            .foregroundStyle(.primary)
                                            .lineLimit(2)
                                            .frame(width: width, alignment: .leading)
                                    }
                                }
                                .buttonStyle(.interactiveCard)
                                .tvFocusLift()
                                .accessibilityIdentifier("collectionArtist-\(artist.id)")
                            }
                        }
                    }
                }
                PlayerClearanceSpacer()
            }
        }
        .loadingCrossfade(isLoading && account.likedAlbums.isEmpty && account.likedArtists.isEmpty)
        .contentCrossfade(on: tab)
        .background(trackLayout.background)
        .musicLibraryNavigationTitle(String(localized: "我的收藏"), enabled: trackLayout.usesPanel)
        #if os(iOS) || os(tvOS)
        #if !os(tvOS)
        .navigationBarTitleDisplayMode(.inline)
        #endif
        #endif
        .onAppear { validateTab() }
        .onChange(of: account.provider) { _ in validateTab() }
        .panelRefresh(key: "collections") { force in
            let scope = account.offlineScope ?? "pending"
            if loadedScope != scope { isLoading = true }
            await account.refreshSublists(force: force)
            guard (account.offlineScope ?? "pending") == scope else { return }
            loadedScope = scope
            isLoading = false
        }
    }
}


enum LibrarySection: Hashable {
    case createdPlaylists, subscribedPlaylists, albums, artists

    var title: String {
        switch self {
        case .createdPlaylists: return String(localized: "创建的歌单")
        case .subscribedPlaylists: return String(localized: "收藏的歌单")
        case .albums: return String(localized: "收藏的专辑")
        case .artists: return String(localized: "收藏的歌手")
        }
    }
}

struct LibrarySectionView: View {
    let section: LibrarySection
    @EnvironmentObject private var account: AccountStore
    @State private var isLoading = true
    @State private var loadedScope: String?

    private var playlists: [PlaylistSummary] {
        if section == .subscribedPlaylists { return account.subscribedPlaylists }
        guard let liked = account.likedSongsPlaylist else { return account.createdPlaylists }
        return [liked] + account.createdPlaylists.filter { $0.id != liked.id }
    }

    private var isEmpty: Bool {
        switch section {
        case .createdPlaylists, .subscribedPlaylists: return playlists.isEmpty
        case .albums: return account.likedAlbums.isEmpty
        case .artists: return account.likedArtists.isEmpty
        }
    }

    var body: some View {
        ScenePreservingScrollView {
            VStack(spacing: Theme.Spacing.section) {
                if isLoading && isEmpty {
                    MusicLibraryCardLoadingView(circularCover: section == .artists)
                } else if let error = account.sublistsError, isEmpty,
                          section == .albums || section == .artists {
                    ErrorStateView(message: error) { Task { await refresh(force: true) } }
                } else if isEmpty {
                    EmptyStateView(icon: "square.stack", title: "暂无内容")
                        .frame(maxWidth: .infinity, minHeight: 300)
                } else {
                    switch section {
                    case .createdPlaylists, .subscribedPlaylists:
                        CompactProfileCardShelf(items: playlists) { playlist, width in
                            NavigationLink(value: Destination.playlist(playlist.id)) {
                                PlaylistCoverCard(playlist: playlist, subtitle: "\(playlist.trackCount) 首",
                                                  size: width, cornerRadius: 10)
                            }.buttonStyle(.interactiveCard)
                            .tvFocusLift()
                        }
                    case .albums:
                        CompactProfileCardShelf(items: account.likedAlbums) { album, width in
                            NavigationLink(value: Destination.album(album.id)) {
                                CoverCardBody(coverURL: album.picUrl?.resizedImageURL(160),
                                              title: album.name, subtitle: album.artistName,
                                              size: width, cornerRadius: 10)
                            }.buttonStyle(.interactiveCard)
                            .tvFocusLift()
                        }
                    case .artists:
                        CompactProfileCardShelf(items: account.likedArtists) { artist, width in
                            NavigationLink(value: Destination.artist(artist.id)) {
                                VStack(spacing: 6) {
                                    CachedAsyncImage(url: artist.picUrl?.resizedImageURL(128))
                                        .frame(width: width, height: width)
                                        .clipShape(Circle())
                                    Text(artist.name)
                                        .font(.caption)
                                        .foregroundStyle(.primary)
                                        .lineLimit(2)
                                        .frame(width: width, alignment: .leading)
                                }
                            }.buttonStyle(.interactiveCard)
                            .tvFocusLift()
                        }
                    }
                }
                PlayerClearanceSpacer()
            }.padding(.top, Theme.Spacing.component)
        }
        .loadingCrossfade(isLoading && isEmpty)
        .monoPageBackground()
        .navigationTitle(section == .createdPlaylists ? account.provider.playlistSectionTitle : section.title)
        #if os(iOS) || os(tvOS)
        #if !os(tvOS)
        .navigationBarTitleDisplayMode(.inline)
        #endif
        #endif
        .panelRefresh(key: "library-section:\(section):\(account.authenticatedAccountID.map(String.init) ?? "guest")") {
            await refresh(force: $0)
        }
    }

    private func refresh(force: Bool) async {
        // Only a scope change (or first load) shows the skeleton:
        // setting isLoading on every 60-second panel cycle made
        // an empty section flicker skeleton/empty forever.
        let scope = "\(section):\(account.offlineScope ?? "pending")"
        if loadedScope != scope { isLoading = true }
        defer {
            loadedScope = scope
            isLoading = false
        }
        switch section {
        case .createdPlaylists, .subscribedPlaylists: await account.refreshLibrary(force: force)
        case .albums, .artists: await account.refreshSublists(force: force)
        }
    }
}
