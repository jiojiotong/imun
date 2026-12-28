import SwiftUI

@MainActor
struct ImunSearchPage: View {
    @State private var query: String
    @State private var queue = ImunSongQueue()
    @State private var offset = 0
    @State private var hasMore = false
    @State private var loading = false
    @State private var request = UUID()
    @State private var error: String?
    @State private var partial = ""
    /// Offset whose page came back partial: it is retried as-is on
    /// load-more instead of advancing past the failed platform's
    /// first page of results.
    @State private var partialOffset: Int?
    @State private var recommendationRefreshID = UUID()
    @Binding private var focusRequested: Bool
    @FocusState private var focused: Bool
    @Environment(\.colorScheme) private var colorScheme
    private let limit = 24
    // Invisible-only input is blank (recommendations), not a
    // search that 422s on the server and replays on retry.
    private var keyword: String { SearchKeywords.cleaned(query) }

    init(query: String = "", focusRequested: Binding<Bool> = .constant(false)) {
        _query = State(initialValue: query)
        _focusRequested = focusRequested
    }

    var body: some View {
        ScrollView {
            LazyVStack(alignment: .leading, spacing: 8) {
                HStack(spacing: 8) {
                    Image(systemName: "magnifyingglass").foregroundStyle(.secondary)
                    TextField("搜索歌曲、歌手或专辑名", text: $query)
                        .textFieldStyle(.plain).autocorrectionDisabled().submitLabel(.search)
                        #if os(iOS) || os(tvOS)
                        .textInputAutocapitalization(.never)
                        #endif
                        .focused($focused)
                        .onSubmit {
                            focused = false
                            // Same keyword again (e.g. after an
                            // error) never re-fires the debounce
                            // task; Return must retry explicitly.
                            if !keyword.isEmpty {
                                Task { await load(reset: true, force: true) }
                            }
                        }
                        .accessibilityLabel("搜索歌曲、歌手或专辑名")
                    if !query.isEmpty {
                        Button { query = ""; focused = true } label: {
                            Image(systemName: "xmark.circle.fill").foregroundStyle(.secondary)
                                .frame(width: 44, height: 44).contentShape(Rectangle())
                        }.buttonStyle(.plain).tvFocusLift().accessibilityLabel("清除搜索")
                    }
                }
                .padding(.leading, 16).padding(.trailing, query.isEmpty ? 16 : 4)
                .frame(minHeight: TVLayout.isTV ? 64 : 48)
                .background(Theme.Mono.fill(colorScheme),
                            in: RoundedRectangle(cornerRadius: 12))
                .tvFocusStroke(focused)
                .padding(.horizontal, Theme.Layout.contentInset).padding(.top, 8)
                HStack(spacing: 12) {
                    Text("网易云 · 汽水音乐")
                        .font(.caption).foregroundStyle(.secondary)
                    #if os(tvOS)
                    // No pull-to-refresh on tvOS; give the shelves
                    // an explicit refresh stop instead.
                    if keyword.isEmpty {
                        Button { recommendationRefreshID = UUID() } label: {
                            Label("刷新推荐", systemImage: "arrow.clockwise")
                                .frame(minHeight: 44).contentShape(Rectangle())
                        }
                        .font(.caption).buttonStyle(.plain).tvFocusLift()
                    }
                    #endif
                    Spacer(minLength: 0)
                }
                .padding(.horizontal, Theme.Layout.contentInset)
                if keyword.isEmpty {
                    ImunRecommendationSection(provider: "qishui", refreshID: recommendationRefreshID).padding(.top, 12)
                    ImunRecommendationSection(provider: "netease", refreshID: recommendationRefreshID).padding(.top, 16)
                } else {
                    if !partial.isEmpty {
                        HStack(spacing: 12) {
                            Text(partial).font(.caption).foregroundStyle(.secondary)
                            Spacer(minLength: 0)
                            // Partial pages are not cached, and only a
                            // forced reload proves the missing source
                            // is back instead of replaying the cache.
                            Button {
                                guard !loading else { return }
                                Task { await load(reset: true, force: true) }
                            } label: {
                                Text("重新搜索").frame(minHeight: 44).contentShape(Rectangle())
                            }
                            .font(.caption).tvFocusLift()
                        }.padding(.horizontal, Theme.Layout.contentInset)
                    }
                    ImunSongRows(queue: queue)
                    if loading && queue.songs.isEmpty {
                        ProgressView().frame(maxWidth: .infinity).padding()
                            .accessibilityLabel("正在搜索")
                    }
                    else if let error {
                        Text(error).font(.subheadline).foregroundStyle(.secondary)
                            .padding(.horizontal, Theme.Layout.contentInset)
                        UnauthorizedLoginButton(message: error)
                            .padding(.horizontal, Theme.Layout.contentInset)
                        Button(offset == 0 ? "重试" : "重试加载更多") {
                            Task { await load(reset: offset == 0, force: true) }
                        }
                            .frame(maxWidth: .infinity, minHeight: 44)
                    } else if queue.songs.isEmpty {
                        Text(partial.isEmpty ? "没有找到相关歌曲" : "其他来源暂时没有结果")
                            .frame(maxWidth: .infinity).foregroundStyle(.secondary).padding()
                        if partial.isEmpty {
                            Button("重新搜索") { Task { await load(reset: true, force: true) } }
                                .frame(maxWidth: .infinity, minHeight: 44)
                        }
                    } else if hasMore || loading {
                        // Prefetch the next page as the button
                        // scrolls into view instead of waiting
                        // for a tap plus a full round trip; the
                        // button remains as the manual fallback.
                        // It also stays (guarded) while loading:
                        // swapping it for a spinner dropped the
                        // tvOS focus that was walking the results.
                        Button {
                            guard !loading else { return }
                            Task { await load(reset: false) }
                        } label: {
                            HStack(spacing: 8) {
                                if loading { ProgressView().controlSize(.small) }
                                Text(loading ? "加载中…" : "加载更多")
                            }
                            .frame(maxWidth: .infinity, minHeight: 44)
                            .contentShape(Rectangle())
                        }
                        .padding()
                        .onAppear {
                            guard hasMore, !loading else { return }
                            Task { await load(reset: false) }
                        }
                    }
                }
                PlayerClearanceSpacer()
            }
        }
        #if !os(tvOS)
        .scrollDismissesKeyboard(.interactively)
        #endif
        .monoPageBackground()
        #if os(tvOS)
        // Land on the search field (Select opens the keyboard);
        // down moves into the shelves/results.
        .defaultFocus($focused, true)
        #endif
        .appRootNavigationTitle(String(localized: "探索"))
        #if !os(tvOS)
        .refreshable {
            if keyword.isEmpty {
                // The recommendation shelves are the page content
                // here; pull-to-refresh used to do nothing.
                recommendationRefreshID = UUID()
                try? await Task.sleep(nanoseconds: 600_000_000)
            } else {
                await load(reset: true, force: true)
            }
        }
        #endif
        .task(id: focusRequested) {
            // onChange never fires for a request already true when
            // this page is created (sidebar sets it before the
            // selection change builds the page), so the Mac field
            // never focused and the flag stayed set. Mirror the
            // platform search page: consume once visible, and on
            // iPad opening Explore must not raise the keyboard.
            guard focusRequested else { return }
            await Task.yield()
            guard !Task.isCancelled, focusRequested else { return }
            focusRequested = false
            #if os(macOS) || os(tvOS)
            // tvOS: focus is the cursor; switching to 探索 lands
            // on the field (Select opens the keyboard).
            focused = true
            #endif
        }
        .task(id: keyword) {
            request = UUID()
            queue = ImunSongQueue()
            loading = !keyword.isEmpty
            offset = 0
            error = nil
            partial = ""
            partialOffset = nil
            hasMore = false
            guard !keyword.isEmpty else { return }
            do { try await Task.sleep(nanoseconds: 350_000_000) } catch { return }
            await load(reset: true)
        }
    }

    private func load(reset: Bool, force: Bool = false) async {
        guard reset || !loading, !keyword.isEmpty else { return }
        let id = UUID()
        request = id
        let term = keyword
        var start = reset ? 0 : offset
        // A load-more after a partial page must bypass the
        // client/server page cache for the requested offset, or
        // a cached one-platform answer replays instead of the
        // server's missing-page recovery draw.
        var pageForce = force || (!reset && partialOffset != nil)
        loading = true
        error = nil
        defer { if id == request { loading = false } }
        do {
            // A page that dedupes to nothing new (the same songs
            // from both platforms, or a retry of a partial offset)
            // must not end paging while the server still has more:
            // keep fetching forward a few pages within this load.
            var extraPages = 0
            while true {
                let page = try await ImunServerAPI.shared.searchSongs(
                    query: term, limit: limit, offset: start, force: pageForce)
                guard request == id, keyword == term, !Task.isCancelled else { return }
                let old = reset && extraPages == 0 ? [] : queue.songs
                let next = ImunSongQueue(old + page.items)
                queue = next
                // Unknown names label as themselves, not as 网易云.
                let names = page.unavailable.map {
                    $0 == "qishui" ? "汽水音乐" : $0 == "netease" ? "网易云" : $0
                }
                    .joined(separator: "、")
                partial = names.isEmpty ? "" : "\(names)暂时无法搜索，已显示其他来源。"
                offset = start + limit
                hasMore = page.hasMore
                if page.unavailable.isEmpty {
                    partialOffset = nil
                } else {
                    // Advance anyway: the server re-asks the failed
                    // platform's missing page first on the next
                    // load-more (its missing-offset walk), while
                    // the healthy platform serves the requested
                    // page. Holding the offset here (the old rule)
                    // trapped the search on page one for as long
                    // as one platform stayed down -- every
                    // load-more replayed the same partial page and
                    // the healthy platform's later results were
                    // unreachable.
                    partialOffset = start
                }
                if next.songs.count > old.count || !page.hasMore || extraPages >= 4 {
                    return
                }
                extraPages += 1
                start = offset
                pageForce = false
            }
        } catch {
            if request == id && keyword == term && !Task.isCancelled { self.error = error.localizedDescription }
        }
    }
}
