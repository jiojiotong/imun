import SwiftUI

/// Search backed only by the enabled custom sources: no official API is
/// called here. LX scripts return songs only — no artists, albums or
/// playlists — so the results are a single song list; there are no tabs
/// and no suggestions. Tapping a row plays through the shared track list,
/// which routes source-only queues to `playSourcedTracks` (see `play` in
/// `PlayerServiceIOS` / `PlayerService`).
@MainActor
final class SearchViewModel: ObservableObject {
    var query: String
    @Published var songs: [Track] = []
    @Published var isLoading = false
    /// True once a search has finished (even with zero hits); false while
    /// the field is being edited, so the empty state does not flash on
    /// every keystroke.
    @Published var hasLoaded = false

    private var generation = UUID()

    init(query: String) {
        self.query = query
    }

    func setQuery(_ newQuery: String) {
        guard newQuery != query else { return }
        generation = UUID()
        isLoading = false
        query = newQuery
        songs = []
        hasLoaded = false
    }

    func load() async {
        let trimmed = query.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        let request = UUID()
        generation = request
        isLoading = true
        defer { if generation == request { isLoading = false } }
        let sourced = await AggregatedSearchService.search(keyword: trimmed)
        guard !Task.isCancelled, generation == request else { return }
        songs = AggregatedSearchService.tracks(for: sourced)
        hasLoaded = true
    }
}

struct SearchView: View {
    private var phoneLayout = PhonePageLayout()
    @StateObject private var model: SearchViewModel
    @State private var searchText: String = ""
    @FocusState private var searchFocused: Bool
    @Binding private var focusRequested: Bool
    #if os(iOS)
    @Environment(\.iPadChrome) private var iPadChrome
    #endif

    init(query: String, focusRequested: Binding<Bool> = .constant(false)) {
        _focusRequested = focusRequested
        _model = StateObject(wrappedValue: SearchViewModel(query: query))
        _searchText = State(initialValue: query)
    }

    var body: some View {
        searchPage
        .onSubmit(of: .search) {
            model.setQuery(searchText)
            #if os(iOS)
            if UIDevice.current.userInterfaceIdiom == .pad, iPadChrome == .legacy {
                searchFocused = false
            }
            #endif
        }
        .onChange(of: searchText) { newValue in
            model.setQuery(newValue)
        }
        .appRootNavigationTitle(searchText.isEmpty
                                ? String(localized: "探索")
                                : String(localized: "搜索：\(searchText)"))
        .task(id: searchText) {
            do { try await Task.sleep(nanoseconds: 400_000_000) } catch { return }
            await model.load()
        }
    }

    @ViewBuilder
    private var searchPage: some View {
        if phoneLayout.isEnabled {
            // The field scrolls with the page instead of living in the tab bar.
            searchContent
        } else {
            #if os(iOS)
            searchContent
            #else
            VStack(spacing: 0) {
                inlineSearchField
                    .padding(.horizontal, Theme.Layout.contentInset)
                    .pageHeaderTopPadding(8)
                    .padding(.bottom, Theme.Spacing.component)
                searchContent
            }
            #endif
        }
    }

    private var inlineSearchField: some View {
        HStack(spacing: Theme.Spacing.small) {
            Image(systemName: "magnifyingglass")
                .foregroundStyle(.secondary)
            TextField("搜索歌曲", text: $searchText)
                .textFieldStyle(.plain)
                .focused($searchFocused)
                #if os(iOS)
                .submitLabel(.search)
                .textInputAutocapitalization(.never)
                #endif
                .autocorrectionDisabled()
                .onSubmit { searchFocused = false }
                .accessibilityLabel("搜索歌曲")
            if !searchText.isEmpty {
                Button {
                    searchText = ""
                } label: {
                    Image(systemName: "xmark.circle.fill")
                        .foregroundStyle(.secondary)
                        .frame(width: 44, height: 44)
                }
                .buttonStyle(.plain)
                .accessibilityLabel("清除搜索")
            }
        }
        .padding(.leading, Theme.Spacing.component)
        .padding(.trailing, searchText.isEmpty ? 16 : 4)
        .frame(minHeight: 48)
        .background(.primary.opacity(0.06), in: RoundedRectangle(cornerRadius: 12))
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("iPadSearchBar")
        .task(id: focusRequested) {
            guard focusRequested else { return }
            // Only a sidebar click requests focus. Consume it once the field is
            // visible so returning from a pushed destination cannot replay it.
            await Task.yield()
            guard !Task.isCancelled, focusRequested else { return }
            focusRequested = false
            #if os(macOS)
            // On iPad, opening Explore must not raise the keyboard; the field
            // focuses only when tapped.
            searchFocused = true
            #endif
        }
        .onDisappear { searchFocused = false }
    }

    @ViewBuilder
    private var searchContent: some View {
        ScenePreservingScrollView {
            VStack(alignment: .leading, spacing: Theme.Spacing.section) {
                #if os(iOS)
                if UIDevice.current.userInterfaceIdiom == .pad || phoneLayout.isEnabled {
                    inlineSearchField
                        .padding(.horizontal, phoneLayout.contentInset)
                        .pageHeaderTopPadding(8)
                }
                #else
                if phoneLayout.isEnabled {
                    inlineSearchField
                        .padding(.horizontal, phoneLayout.contentInset)
                        .pageHeaderTopPadding(8)
                }
                #endif
                if !searchText.trimmingCharacters(in: .whitespaces).isEmpty {
                    if model.isLoading && model.songs.isEmpty {
                        MusicLibraryLoadingView(rowsPerColumn: 7, scrollsHorizontally: false,
                                                showsHorizontalPanel: searchSongsShowPanel)
                    } else if model.songs.isEmpty, model.hasLoaded {
                        EmptyStateView(icon: "magnifyingglass", title: "音乐源里没找到这首歌")
                            .frame(minHeight: 300)
                    } else {
                        MusicTrackPanel(tracks: model.songs)
                    }
                } else {
                    // 探索 has no separate 精选 page in any layout: browse here.
                    ExploreShelves()
                }
                PlayerClearanceSpacer()
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    private var searchSongsShowPanel: Bool { !phoneLayout.isEnabled }
}
