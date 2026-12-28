import SwiftUI

/// Compact, one-row, four-column horizontal shelf for the profile collection
/// lists. The caller owns the navigation destination for each item.
struct CompactProfileCardShelf<Item: Identifiable, Card: View>: View {
    let items: [Item]
    var loading = HorizontalPageLoading()
    @ViewBuilder let card: (Item, CGFloat) -> Card
    private let spacing: CGFloat = 10

    var body: some View {
        GeometryReader { proxy in
            let inset = Theme.Layout.contentInset
            let width = max(1, (proxy.size.width - inset * 2 - spacing * 3) / 4)
            HorizontalPagingScrollView(itemCount: items.count,
                                       resetKey: items.first.map { AnyHashable($0.id) } ?? AnyHashable(0),
                                       spacing: spacing, loading: loading) { visibleCount in
                LazyHStack(alignment: .top, spacing: spacing) {
                    ForEach(items.prefix(visibleCount)) { item in
                        card(item, width)
                            .frame(width: width)
                    }
                }
            } placeholder: {
                HorizontalCardLoadingColumn(rows: 1, width: width, cornerRadius: 10)
            }
            .compatScrollClipDisabled()
            .frame(height: width + 58 + TVLayout.shelfLiftPadding * 2)
        }
        .frame(minHeight: 140)
    }
}
