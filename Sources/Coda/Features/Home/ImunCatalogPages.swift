import SwiftUI

@MainActor
struct ImunHomePage: View {
    var body: some View {
        ScrollView {
            LazyVStack(alignment: .leading, spacing: 26) {
                ImunPublicModes()
                ImunRecommendationSection(provider: "qishui")
                ImunRecommendationSection(provider: "netease")
                ImunRecommendationSection(provider: "radio")
                PlayerClearanceSpacer()
            }
            .padding(.top, 12)
        }
        .appRootNavigationTitle(String(localized: "推荐"))
    }
}

@MainActor
struct ImunRecommendationSection: View {
    let provider: String
    @State private var items: [ImunCatalogItem] = []
    @State private var error: String?
    @State private var request = UUID()
    @State private var loading = false
    private var label: String {
        if provider == "radio" { return "汽水电台" }
        return provider == "qishui" ? "汽水推荐歌单" : "网易云推荐歌单"
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack {
                Text(label).font(Theme.Typography.sectionTitle)
                Spacer()
                if loading { ProgressView() }
                else {
                    Button { request = UUID() } label: {
                        Image(systemName: "arrow.clockwise").frame(width: 38, height: 38)
                    }.buttonStyle(.plain).accessibilityLabel("刷新\(label)")
                }
            }.padding(.horizontal, Theme.Layout.contentInset)
            if let error {
                Text(error).font(.subheadline).foregroundStyle(.secondary)
                    .padding(.horizontal, Theme.Layout.contentInset)
            }
            if !items.isEmpty { ImunCardRow(items: items) }
            else if loading { ProgressView().frame(maxWidth: .infinity, minHeight: 110) }
        }
        .task(id: request) {
            let id = request
            loading = true
            error = nil
            defer { if id == request { loading = false } }
            do {
                let result = try await ImunServerAPI.shared.playlists(provider: provider)
                guard id == request, !Task.isCancelled else { return }
                var seen = Set<String>()
                items = result.filter { seen.insert($0.key).inserted }
                if items.isEmpty { error = "暂无公开歌单" }
            } catch {
                if !Task.isCancelled && id == request { self.error = error.localizedDescription }
            }
        }
    }
}

@MainActor
struct ImunCardRow: View {
    let items: [ImunCatalogItem]
    @State private var availableWidth: CGFloat = 0
    @ScaledMetric(relativeTo: .caption) private var titleHeight: CGFloat = 38
    private let spacing: CGFloat = 10
    private var side: CGFloat { max(1, (availableWidth - 2 * Theme.Layout.contentInset - 3 * spacing) / 4) }
    @ObservedObject private var favorites = ImunFavoritesStore.shared
    @Environment(\.openLogin) private var openLogin

    var body: some View {
        ScrollView(.horizontal, showsIndicators: false) {
            LazyHStack(alignment: .top, spacing: spacing) {
                ForEach(items, id: \.key) { item in
                    NavigationLink {
                        if item.kind == "album" || item.kind == "artist" {
                            ImunSearchPage(query: item.title)
                        } else { ImunPlaylistView(item: item) }
                    } label: {
                        VStack(alignment: .leading, spacing: 6) {
                            artwork(item)
                            Text(item.title).font(.caption.weight(.medium))
                                .lineLimit(2).multilineTextAlignment(.leading)
                                .frame(width: side, alignment: .leading)
                        }.frame(width: side)
                    }
                    .buttonStyle(.plain)
                    .contextMenu {
                        Button(favorites.contains(item) ? "取消收藏" : "收藏到 imun") {
                            guard ImunServerAPI.shared.isLoggedIn else { openLogin(); return }
                            guard !favorites.isLoading else { return }
                            Task {
                                do { try await favorites.toggle(item) }
                                catch is CancellationError { return }
                                catch { ToastCenter.shared.show(error.localizedDescription) }
                            }
                        }
                    }
                }
            }
            .padding(.horizontal, Theme.Layout.contentInset)
        }
        .frame(height: side + titleHeight + 6, alignment: .top)
        .background(GeometryReader { geometry in
            Color.clear.onAppear { availableWidth = geometry.size.width }
                .onChange(of: geometry.size.width) { availableWidth = $0 }
        })
    }

    @ViewBuilder private func artwork(_ item: ImunCatalogItem) -> some View {
        ZStack(alignment: .bottomTrailing) {
            if item.coverURL.isEmpty {
                Image(systemName: item.kind == "artist" ? "person.fill" : "music.note.list")
                    .font(.title2).foregroundStyle(Theme.accent)
                    .frame(width: side, height: side).background(Theme.accent.opacity(0.09))
            } else {
                CachedAsyncImage(url: item.coverURL.resizedImageURL(256))
                    .frame(width: side, height: side)
            }
            if favorites.contains(item) {
                Image(systemName: "star.fill").font(.caption2).foregroundStyle(.white)
                    .padding(5).background(.black.opacity(0.5), in: Circle()).padding(5)
            }
        }
        .clipShape(RoundedRectangle(cornerRadius: item.kind == "artist" ? side / 2 : 10, style: .continuous))
    }
}

@MainActor
struct ImunSaveButton: View {
    let item: ImunCatalogItem
    @ObservedObject private var favorites = ImunFavoritesStore.shared
    @Environment(\.openLogin) private var openLogin
    @State private var saving = false
    var body: some View {
        let saved = favorites.contains(item)
        Button {
            guard ImunServerAPI.shared.isLoggedIn else { openLogin(); return }
            guard !favorites.isLoading else { return }
            saving = true
            Task {
                defer { saving = false }
                do { try await favorites.toggle(item) }
                catch is CancellationError { return }
                catch { ToastCenter.shared.show(error.localizedDescription) }
            }
        } label: {
            Group {
                if saving { ProgressView() }
                else {
                    let symbol = item.kind == "song" ? "heart" : "star"
                    Image(systemName: saved ? symbol + ".fill" : symbol)
                        .font(.title3).foregroundStyle(saved ? Theme.accent : Color.secondary)
                }
            }.frame(width: 44, height: 44).contentShape(Rectangle())
        }
        .buttonStyle(.plain).disabled(saving || favorites.isLoading)
        .opacity(favorites.isLoading ? 0.45 : 1)
        .accessibilityLabel(saved ? "取消收藏" : "收藏到 imun")
    }
}

@MainActor
struct ImunSongRows: View {
    let queue: ImunSongQueue
    @ObservedObject private var favorites = ImunFavoritesStore.shared
    @Environment(\.openLogin) private var openLogin

    var body: some View {
        ForEach(queue.songs, id: \.key) { item in
            HStack(spacing: 4) {
                Button { queue.play(item) } label: {
                    HStack(spacing: 10) {
                        CachedAsyncImage(url: item.coverURL.resizedImageURL(128))
                            .frame(width: 46, height: 46)
                            .clipShape(RoundedRectangle(cornerRadius: 7, style: .continuous))
                        VStack(alignment: .leading, spacing: 5) {
                            Text(item.title).font(.body.weight(.medium)).lineLimit(1)
                            HStack(spacing: 6) {
                                Text(item.platformName).font(.caption2.weight(.medium))
                                    .foregroundStyle(Theme.accent).fixedSize()
                                Text(item.subtitle).font(.caption).foregroundStyle(.secondary).lineLimit(1)
                            }
                        }
                        Spacer(minLength: 0)
                        if let duration = item.durationMS, duration > 0 {
                            Text(String(format: "%d:%02d", duration / 60000, duration / 1000 % 60))
                                .font(.caption.monospacedDigit()).foregroundStyle(.secondary)
                        }
                    }.contentShape(Rectangle())
                }.buttonStyle(.plain)
                ImunSaveButton(item: item)
            }
            .contextMenu {
                Button("播放") { queue.play(item) }
                if let album = item.related("album") { saveRelated(album, label: "专辑") }
                if let artist = item.related("artist") { saveRelated(artist, label: "歌手") }
            }
            .padding(.leading, Theme.Layout.contentInset)
            .padding(.trailing, 10).padding(.vertical, 7)
        }
    }

    private func saveRelated(_ item: ImunCatalogItem, label: String) -> some View {
        Button((favorites.contains(item) ? "取消收藏" : "收藏") + label + " · " + item.title) {
            guard ImunServerAPI.shared.isLoggedIn else { openLogin(); return }
            Task {
                do { try await favorites.toggle(item) }
                catch is CancellationError { return }
                catch { ToastCenter.shared.show(error.localizedDescription) }
            }
        }
    }
}

@MainActor
struct ImunPlaylistView: View {
    let item: ImunCatalogItem
    @State private var queue = ImunSongQueue()
    @State private var loading = true
    @State private var error: String?
    @State private var request = UUID()
    @State private var filter = ""
    private var visible: ImunSongQueue {
        guard !filter.isEmpty else { return queue }
        return ImunSongQueue(queue.songs.filter {
            $0.title.localizedCaseInsensitiveContains(filter) || $0.subtitle.localizedCaseInsensitiveContains(filter)
        })
    }
    var body: some View {
        ScrollView {
            LazyVStack(spacing: 0) {
                HStack(spacing: 14) {
                    CachedAsyncImage(url: item.coverURL.resizedImageURL(320))
                        .frame(width: 92, height: 92).clipShape(RoundedRectangle(cornerRadius: 12))
                    VStack(alignment: .leading, spacing: 6) {
                        Text(item.title).font(.headline).lineLimit(3)
                        Text(item.platformName).font(.subheadline).foregroundStyle(.secondary)
                        if !loading && error == nil {
                            Text("当前可读 \(queue.songs.count) 首").font(.caption).foregroundStyle(.secondary)
                        }
                    }.frame(maxWidth: .infinity, alignment: .leading)
                    ImunSaveButton(item: item)
                }.padding(Theme.Layout.contentInset)
                if loading { ProgressView().padding() }
                else if let error {
                    Text(error).foregroundStyle(.secondary).padding()
                    Button("重新加载") { request = UUID() }
                } else if queue.songs.isEmpty {
                    Text("当前暂无可读取的公开曲目，仍可收藏歌单。")
                        .font(.subheadline).foregroundStyle(.secondary).padding()
                    Button("重新加载") { request = UUID() }
                } else {
                    Button { queue.play() } label: {
                        Label("播放全部", systemImage: "play.fill").frame(maxWidth: .infinity, minHeight: 32)
                    }.buttonStyle(.borderedProminent).padding(.horizontal, Theme.Layout.contentInset)
                    if item.kind == "radio" {
                        Button("刷新电台曲目") { request = UUID() }.padding(.top, 10)
                    }
                    TextField(item.kind == "radio" ? "在电台中搜索" : "在歌单中搜索", text: $filter).textFieldStyle(.roundedBorder)
                        .padding(Theme.Layout.contentInset)
                    ImunSongRows(queue: visible)
                }
                PlayerClearanceSpacer()
            }
        }
        .navigationTitle(item.kind == "radio" ? "电台" : "歌单")
        #if os(iOS)
        .navigationBarTitleDisplayMode(.inline)
        #endif
        .task(id: request) {
            let id = request
            error = nil
            loading = true
            defer { if id == request { loading = false } }
            do {
                let detail = try await ImunServerAPI.shared.playlist(item)
                guard id == request, !Task.isCancelled else { return }
                queue = ImunSongQueue(detail.items)
            } catch { if id == request && !Task.isCancelled { self.error = error.localizedDescription } }
        }
    }
}

@MainActor
private struct ImunPublicModes: View {
    @State private var modes: [ImunServerAPI.Mode] = []
    @State private var selected: String?
    @State private var pending: String?
    @State private var task: Task<Void, Never>?
    @State private var recent: [String] = []
    @State private var generation = UUID()
    @State private var failed = false
    @State private var reload = UUID()

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            if failed {
                Button("模式加载失败，点此重试") { reload = UUID() }
            } else if modes.isEmpty { ProgressView().frame(maxWidth: .infinity) }
            else {
                ScrollView(.horizontal, showsIndicators: false) {
                    LazyHStack(spacing: 10) {
                        ForEach(modes) { mode in
                            ListeningModeTile(title: mode.title, icon: icon(mode.id), isSelected: selected == mode.id,
                                              isPending: pending == mode.id) { play(mode) }
                                .frame(width: 98, height: 98)
                        }
                    }.padding(.horizontal, Theme.Layout.contentInset)
                }
            }
        }
        .task(id: reload) {
            failed = false
            do { modes = try await ImunServerAPI.shared.modes() }
            catch { if !Task.isCancelled { failed = true } }
        }
        .onDisappear { task?.cancel(); pending = nil }
    }

    private func icon(_ key: String) -> Image {
        #if os(iOS)
        ListeningModeIcons.image(for: key)
        #else
        Image(systemName: "music.note")
        #endif
    }

    private func play(_ mode: ImunServerAPI.Mode) {
        task?.cancel()
        generation = UUID()
        let id = generation
        pending = mode.id
        task = Task { @MainActor in
            defer { if generation == id { pending = nil } }
            do {
                let songs = try await ImunServerAPI.shared.modeSongs(mode)
                guard generation == id, !Task.isCancelled else { return }
                let current = PlayerService.shared.currentTrack
                let eligible = songs.filter { item in
                    item.id != current?.platformSong?.lxPlatformID &&
                    (item.title != current?.name || item.subtitle != current?.artistNames)
                }
                guard let start = eligible.first(where: { !recent.contains($0.key) }) ?? eligible.first else {
                    ToastCenter.shared.show("暂无其他推荐歌曲，请稍后再试")
                    return
                }
                recent = Array(([start.key] + recent).prefix(12))
                ImunSongQueue([start] + eligible).play()
                selected = mode.id
            } catch { if generation == id && !Task.isCancelled { ToastCenter.shared.show(error.localizedDescription) } }
        }
    }
}
