import SwiftUI

@MainActor
final class NeteaseRecommendationShelfModel: ObservableObject {
    @Published private(set) var playlists: [PlaylistSummary] = []
    @Published private(set) var isLoading = false
    private var loadedScope: String?

    func load(loggedIn: Bool) async {
        guard loggedIn else {
            playlists = []
            return
        }
        let scope = NeteaseClient.shared.authenticationFingerprint ?? "guest"
        guard loadedScope != scope || playlists.isEmpty else { return }
        isLoading = true
        loadedScope = scope
        defer { isLoading = false }
        do {
            let result = try await PlatformMusicAPI.shared.neteaseRecommendedPlaylists(limit: 30)
            guard !Task.isCancelled else { return }
            playlists = result
        } catch {
            playlists = []
        }
    }
}

/// NetEase's catalog-only recommendation shelf. It is intentionally shown
/// alongside Qishui recommendations without changing the active provider.
struct NeteaseRecommendationShelf: View {
    @EnvironmentObject private var account: AccountStore
    @StateObject private var model = NeteaseRecommendationShelfModel()
    var cardWidth: CGFloat = HomeLayout.coverSize

    var body: some View {
        if model.isLoading && model.playlists.isEmpty {
            ProgressView().frame(maxWidth: .infinity, minHeight: 120)
        } else if !model.playlists.isEmpty {
            VStack(alignment: .leading, spacing: 0) {
                SectionHeader(title: "网易云推荐歌单")
                    .frame(maxWidth: .infinity, minHeight: HomeLayout.headerHeight, alignment: .leading)
                    .padding(.bottom, HomeLayout.headerSpacing)
                    .padding(.horizontal, Theme.Layout.contentInset)
                HomeCoverShelf(items: model.playlists, cardWidth: cardWidth) { playlist in
                    NavigationLink(value: Destination.playlist(playlist.id)) {
                        PlaylistCoverCard(playlist: playlist, subtitle: "网易云", size: cardWidth) {
                            Task { await play(playlist) }
                        }
                    }
                    .buttonStyle(.interactiveCard)
                }
            }
        }
        Color.clear
            .frame(height: 0)
            .task(id: NeteaseClient.shared.authenticationFingerprint ?? "guest") {
                await model.load(loggedIn: account.isLoggedIn)
            }
    }

    private func play(_ playlist: PlaylistSummary) async {
        do {
            let detail = try await PlatformMusicAPI.shared.playlistDetail(id: playlist.id)
            guard !detail.playlist.tracks.isEmpty else { return }
            PlayerService.shared.playSourcedTracks(detail.playlist.tracks)
        } catch {
            ToastCenter.shared.show(error.localizedDescription)
        }
    }
}
