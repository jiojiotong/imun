import SwiftUI

/// A compact one-row shelf for playlists and radio cards.
/// Four cards fit the iPhone viewport; additional cards are revealed by
/// horizontal scrolling instead of creating a second row.
struct CompactPlaylistShelf: View {
    let playlists: [PlaylistSummary]
    var loading = HorizontalPageLoading()
    var subtitle: (PlaylistSummary) -> String? = { _ in nil }
    let onPlay: (PlaylistSummary) -> Void

    private var spacing: CGFloat { TVLayout.isTV ? 24 : 10 }
    /// Title allowance under the cover; scales with Dynamic Type
    /// instead of clipping two caption lines at large sizes.
    @ScaledMetric(relativeTo: .caption) private var titleAllowance: CGFloat = TVLayout.isTV ? 84 : 58

    var body: some View {
        GeometryReader { proxy in
            let inset = TVLayout.contentInset
            let available = max(1, proxy.size.width - inset * 2)
            // Four across on phone/iPad; on TV the same formula made
            // 327pt cards, so cap at the shared TV card size and let
            // the shelf scroll with a peek of the next card.
            let cardWidth = min(TVLayout.cardSize,
                                max(1, (available - spacing * 3) / 4))
            HorizontalPagingScrollView(
                itemCount: playlists.count,
                resetKey: playlists.first.map { AnyHashable($0.id) } ?? AnyHashable(0),
                pageSize: 12, horizontalInset: inset, spacing: spacing, loading: loading) { visibleCount in
                    LazyHStack(alignment: .top, spacing: spacing) {
                        ForEach(playlists.prefix(visibleCount)) { playlist in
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
                            .tvFocusLift()
                            .frame(width: cardWidth)
                        }
                    }
                } placeholder: {
                    HorizontalCardLoadingColumn(rows: 1, width: cardWidth, cornerRadius: 10)
                }
                .tvFocusSection()
                .compatScrollClipDisabled()
                .frame(height: cardWidth + titleAllowance + TVLayout.shelfLiftPadding * 2)
        }
        .frame(minHeight: 142)
    }
}
