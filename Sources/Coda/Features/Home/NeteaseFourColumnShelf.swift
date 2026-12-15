import SwiftUI

/// A compact one-row shelf for playlists and radio cards.
/// Four cards fit the iPhone viewport; additional cards are revealed by
/// horizontal scrolling instead of creating a second row.
struct CompactPlaylistShelf: View {
    let playlists: [PlaylistSummary]
    var subtitle: (PlaylistSummary) -> String? = { _ in nil }
    let onPlay: (PlaylistSummary) -> Void

    private let spacing: CGFloat = 10

    var body: some View {
        GeometryReader { proxy in
            let inset = Theme.Layout.contentInset
            let available = max(1, proxy.size.width - inset * 2)
            let cardWidth = max(1, (available - spacing * 3) / 4)
            ScenePreservingScrollView(.horizontal, showsIndicators: false) {
                LazyHStack(alignment: .top, spacing: spacing) {
                    ForEach(playlists) { playlist in
                        NavigationLink(value: Destination.playlist(playlist.id)) {
                            PlaylistCoverCard(
                                playlist: playlist,
                                subtitle: subtitle(playlist),
                                size: cardWidth,
                                cornerRadius: 12) {
                                    onPlay(playlist)
                                }
                        }
                        .buttonStyle(.interactiveCard)
                        .frame(width: cardWidth)
                    }
                }
                .padding(.horizontal, inset)
            }
            .compatScrollClipDisabled()
        }
        .frame(height: 150)
    }
}
