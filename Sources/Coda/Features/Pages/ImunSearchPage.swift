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
    @Binding private var focusRequested: Bool
    @FocusState private var focused: Bool
    private let limit = 24
    private var keyword: String { query.trimmingCharacters(in: .whitespacesAndNewlines) }

    init(query: String = "", focusRequested: Binding<Bool> = .constant(false)) {
        _query = State(initialValue: query)
        _focusRequested = focusRequested
    }

    var body: some View {
        ScrollView {
            LazyVStack(alignment: .leading, spacing: 8) {
                HStack {
                    Image(systemName: "magnifyingglass").foregroundStyle(.secondary)
                    TextField("搜索歌曲、歌手或专辑名", text: $query)
                        .textFieldStyle(.plain).autocorrectionDisabled().submitLabel(.search)
                        .focused($focused).onSubmit { focused = false }
                    if !query.isEmpty {
                        Button { query = "" } label: {
                            Image(systemName: "xmark.circle.fill").foregroundStyle(.secondary)
                        }.buttonStyle(.plain).accessibilityLabel("清除搜索")
                    }
                }
                .padding(12).background(.secondary.opacity(0.10), in: RoundedRectangle(cornerRadius: 12))
                .padding(.horizontal, Theme.Layout.contentInset).padding(.top, 8)
                Text("网易云 · 汽水音乐")
                    .font(.caption).foregroundStyle(.secondary).padding(.horizontal, Theme.Layout.contentInset)
                if keyword.isEmpty {
                    ImunRecommendationSection(provider: "qishui").padding(.top, 12)
                    ImunRecommendationSection(provider: "netease").padding(.top, 16)
                } else {
                    if !partial.isEmpty {
                        HStack(spacing: 12) {
                            Text(partial).font(.caption).foregroundStyle(.secondary)
                            Spacer(minLength: 0)
                            // Partial pages are not cached, and only a
                            // forced reload proves the missing source
                            // is back instead of replaying the cache.
                            Button("重新搜索") { Task { await load(reset: true, force: true) } }
                                .font(.caption).disabled(loading)
                        }.padding(.horizontal, Theme.Layout.contentInset)
                    }
                    ImunSongRows(queue: queue)
                    if loading { ProgressView().frame(maxWidth: .infinity).padding() }
                    else if let error {
                        Text(error).font(.subheadline).foregroundStyle(.secondary).padding(.horizontal)
                        Button("重试") { Task { await load(reset: offset == 0, force: true) } }
                            .frame(maxWidth: .infinity)
                    } else if queue.songs.isEmpty {
                        Text("没有找到相关歌曲").frame(maxWidth: .infinity).foregroundStyle(.secondary).padding()
                        Button("重新搜索") { Task { await load(reset: true, force: true) } }
                            .frame(maxWidth: .infinity)
                    } else if hasMore {
                        Button("加载更多") { Task { await load(reset: false) } }.frame(maxWidth: .infinity).padding()
                    }
                }
                PlayerClearanceSpacer()
            }
        }
        .appRootNavigationTitle(String(localized: "探索"))
        .refreshable {
            if !keyword.isEmpty { await load(reset: true, force: true) }
        }
        .onChange(of: focusRequested) { value in
            if value { focused = true; focusRequested = false }
        }
        .task(id: keyword) {
            request = UUID()
            queue = ImunSongQueue()
            loading = !keyword.isEmpty
            offset = 0
            error = nil
            partial = ""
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
        let start = reset ? 0 : offset
        loading = true
        error = nil
        defer { if id == request { loading = false } }
        do {
            let page = try await ImunServerAPI.shared.searchSongs(query: term, limit: limit, offset: start, force: force)
            guard request == id, keyword == term, !Task.isCancelled else { return }
            let old = reset ? [] : queue.songs
            let next = ImunSongQueue(old + page.items)
            hasMore = page.hasMore && next.songs.count > old.count
            queue = next
            offset = start + limit
            let names = page.unavailable.map { $0 == "qishui" ? "汽水音乐" : "网易云" }.joined(separator: "、")
            partial = names.isEmpty ? "" : "\(names)暂时无法搜索，已显示其他来源。"
        } catch {
            if request == id && keyword == term && !Task.isCancelled { self.error = error.localizedDescription }
        }
    }
}
