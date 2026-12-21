import SwiftUI
import Combine

@MainActor
struct ImunHomePage: View {
    /// Pull-to-refresh token: sections/modes reload forced when it
    /// changes. The home page had no refreshable at all, and modes
    /// had no refresh entry once loaded.
    @State private var refreshID = UUID()

    var body: some View {
        ScrollView {
            LazyVStack(alignment: .leading, spacing: 26) {
                ImunPublicModes(refreshID: refreshID)
                ImunRecommendationSection(provider: "qishui", refreshID: refreshID)
                ImunRecommendationSection(provider: "netease", refreshID: refreshID)
                ImunRecommendationSection(provider: "radio", refreshID: refreshID)
                PlayerClearanceSpacer()
            }
            .padding(.top, 12)
        }
        .monoPageBackground()
        .appRootNavigationTitle(String(localized: "推荐"))
        .refreshable {
            refreshID = UUID()
            // Sections load independently; keep the spinner up
            // briefly so the gesture reads as accepted.
            try? await Task.sleep(nanoseconds: 600_000_000)
        }
    }
}

@MainActor
struct ImunRecommendationSection: View {
    let provider: String
    var refreshID: UUID? = nil
    @State private var items: [ImunCatalogItem] = []
    @State private var error: String?
    @State private var request = UUID()
    @State private var loading = false
    /// Set by the refresh button so the next load bypasses the catalog
    /// cache; a plain re-appearance keeps using the cached page.
    @State private var forceRefresh = false
    @ObservedObject private var api = ImunServerAPI.shared
    /// Account the displayed items belong to; a switch must not
    /// keep showing (or seed from) the previous account's shelf.
    @State private var loadedScope: String?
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
                    Button { forceRefresh = true; request = UUID() } label: {
                        Image(systemName: "arrow.clockwise").frame(width: 44, height: 44).contentShape(Rectangle())
                    }.buttonStyle(.plain).accessibilityLabel("刷新\(label)")
                }
            }.padding(.horizontal, Theme.Layout.contentInset)
            if let error {
                HStack(spacing: 12) {
                    Text(error).font(.subheadline).foregroundStyle(.secondary)
                    if !loading {
                        Button { forceRefresh = true; request = UUID() } label: {
                            Text("重试").frame(minHeight: 44).contentShape(Rectangle())
                        }
                        .font(.subheadline)
                    }
                }.padding(.horizontal, Theme.Layout.contentInset)
            }
            if !items.isEmpty { ImunCardRow(items: items) }
            else if loading { ProgressView().frame(maxWidth: .infinity, minHeight: 110) }
        }
        .onChange(of: refreshID) { _ in
            forceRefresh = true
            request = UUID()
        }
        .task(id: "\(request)|\(api.tokenRevision)") {
            let id = request
            let force = forceRefresh
            forceRefresh = false
            let scope = ImunCatalogSnapshotStore.currentScope
            if loadedScope != scope {
                loadedScope = scope
                // Cold start / account switch: seed the last-known
                // shelf immediately instead of a blank spinner
                // until the network answers (or times out offline).
                items = ImunCatalogSnapshotStore.shelf(provider: provider, scope: scope)
            }
            loading = true
            error = nil
            defer { if id == request { loading = false } }
            do {
                let result = try await ImunServerAPI.shared.playlists(provider: provider, force: force)
                guard id == request, !Task.isCancelled,
                      ImunCatalogSnapshotStore.currentScope == scope else { return }
                var seen = Set<String>()
                items = result.filter { seen.insert($0.key).inserted }
                ImunCatalogSnapshotStore.saveShelf(items, provider: provider, scope: scope)
                if items.isEmpty { error = "暂无公开歌单" }
            } catch {
                if !Task.isCancelled && id == request,
                   ImunCatalogSnapshotStore.currentScope == scope {
                    // With a seeded shelf on screen the error is a
                    // notice, not a replacement for the catalog.
                    self.error = items.isEmpty
                        ? error.localizedDescription
                        : "离线显示上次内容 · \(error.localizedDescription)"
                }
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
    /// Four across on a phone; capped at the shared card size so
    /// iPad/Mac shelves do not balloon to quarter-window covers.
    private var side: CGFloat {
        min(Theme.Layout.cardSize,
            max(1, (availableWidth - 2 * Theme.Layout.contentInset - 3 * spacing) / 4))
    }
    @ObservedObject private var favorites = ImunFavoritesStore.shared
    @Environment(\.openLogin) private var openLogin
    @Environment(\.colorScheme) private var colorScheme

    var body: some View {
        ScrollView(.horizontal, showsIndicators: false) {
            LazyHStack(alignment: .top, spacing: spacing) {
                ForEach(items, id: \.key) { item in
                    NavigationLink {
                        if item.kind == "album" || item.kind == "artist" {
                            // Album titles repeat across artists;
                            // searching the bare title landed on
                            // whichever same-named album ranked
                            // first. The subtitle is the artist.
                            ImunSearchPage(query: item.kind == "album"
                                && !item.subtitle.isEmpty && item.subtitle != item.title
                                ? "\(item.title) \(item.subtitle)" : item.title)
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
                    .accessibilityLabel("\(kindLabel(item))：\(item.title)")
                    .accessibilityHint(favorites.contains(item) ? "已收藏，长按可取消收藏" : "长按可收藏到 imun")
                    .contextMenu {
                        Button(favorites.contains(item) ? "取消收藏" : "收藏到 imun") {
                            guard ImunServerAPI.shared.isLoggedIn else { openLogin(); return }
                            Task {
                                do { try await favorites.toggle(item) }
                                catch is CancellationError { return }
                                catch { ToastCenter.shared.show(error.localizedDescription) }
                            }
                        }
                        .disabled(favorites.isLoading)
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

    private func kindLabel(_ item: ImunCatalogItem) -> String {
        switch item.kind {
        case "album": return "专辑"
        case "artist": return "歌手"
        case "radio": return "电台"
        default: return "歌单"
        }
    }

    @ViewBuilder private func artwork(_ item: ImunCatalogItem) -> some View {
        ZStack(alignment: .bottomTrailing) {
            if item.coverURL.isEmpty {
                Image(systemName: item.kind == "artist" ? "person.fill" : "music.note.list")
                    .font(.title2).foregroundStyle(.secondary)
                    .frame(width: side, height: side)
                    .background(Theme.Mono.placeholder(colorScheme).opacity(0.55))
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
                        .font(.title3).foregroundStyle(saved ? Color.primary : Color.secondary)
                }
            }.frame(width: 44, height: 44).contentShape(Rectangle())
        }
        .buttonStyle(.plain).disabled(saving || favorites.isLoading)
        .opacity(favorites.isLoading ? 0.45 : 1)
        .accessibilityLabel(saved ? "取消收藏\(item.title)" : "收藏\(item.title)到 imun")
    }
}

@MainActor
struct ImunSongRows: View {
    let queue: ImunSongQueue
    @ObservedObject private var favorites = ImunFavoritesStore.shared
    @StateObject private var playing = ImunPlayingState()
    @Environment(\.openLogin) private var openLogin
    @State private var addToPlaylistTrack: Track?

    var body: some View {
        ForEach(queue.songs, id: \.key) { item in
            HStack(spacing: 4) {
                Button { queue.play(item) } label: {
                    HStack(spacing: 10) {
                        CachedAsyncImage(url: item.coverURL.resizedImageURL(128))
                            .frame(width: 46, height: 46)
                            .clipShape(RoundedRectangle(cornerRadius: 7, style: .continuous))
                        VStack(alignment: .leading, spacing: 5) {
                            Text(item.title)
                                .font(.body.weight(isCurrent(item) ? .semibold : .medium))
                                .lineLimit(1)
                            HStack(spacing: 6) {
                                Text(item.platformName).font(.caption2.weight(.medium))
                                    .foregroundStyle(.secondary).fixedSize()
                                Text(item.subtitle).font(.caption).foregroundStyle(.secondary).lineLimit(1)
                            }
                        }
                        Spacer(minLength: 0)
                        if isCurrent(item) {
                            Image(systemName: playing.isPlaying
                                  ? "speaker.wave.2.fill" : "pause.fill")
                                .font(.caption).foregroundStyle(.primary)
                                .accessibilityHidden(true)
                        }
                        if let duration = item.durationMS, duration > 0 {
                            Text(imunDurationText(duration))
                                .font(.caption.monospacedDigit()).foregroundStyle(.secondary)
                        }
                    }.contentShape(Rectangle())
                }.buttonStyle(.plain)
                .accessibilityLabel(isCurrent(item)
                    ? "\(playing.isPlaying ? "正在播放" : "已暂停")：\(item.title)，\(item.subtitle)"
                    : "\(item.title)，\(item.subtitle)")
                ImunSaveButton(item: item)
            }
            .contextMenu {
                Button("播放") { queue.play(item) }
                Button("添加到歌单…") {
                    guard ImunServerAPI.shared.isLoggedIn else { openLogin(); return }
                    guard let track = item.track() else {
                        ToastCenter.shared.show("这首歌暂时无法添加到歌单")
                        return
                    }
                    // The picker resolves the song through the catalog
                    // registry; a row that was never played is not in it
                    // yet, so register it the way playback would.
                    PlatformMusicAPI.shared.restore(track)
                    addToPlaylistTrack = track
                }
                if let album = item.related("album") { saveRelated(album, label: "专辑") }
                if let artist = item.related("artist") { saveRelated(artist, label: "歌手") }
            }
            .padding(.leading, Theme.Layout.contentInset)
            .padding(.trailing, 10).padding(.vertical, 7)
        }
        .sheet(item: $addToPlaylistTrack) { track in
            ImunPersonalLists(track: track)
        }
    }

    private func isCurrent(_ item: ImunCatalogItem) -> Bool {
        guard let index = queue.songs.firstIndex(where: { $0.key == item.key }),
              queue.tracks.indices.contains(index) else { return false }
        return playing.trackID == queue.tracks[index].id
    }

    private func saveRelated(_ item: ImunCatalogItem, label: String) -> some View {
        Button((favorites.contains(item) ? "取消收藏" : "收藏") + label + " · " + item.title) {
            guard ImunServerAPI.shared.isLoggedIn else { openLogin(); return }
            guard !favorites.isLoading else { return }
            Task {
                do { try await favorites.toggle(item) }
                catch is CancellationError { return }
                catch { ToastCenter.shared.show(error.localizedDescription) }
            }
        }
        .disabled(favorites.isLoading)
    }
}

@MainActor
struct ImunPlaylistView: View {
    let item: ImunCatalogItem
    @State private var queue = ImunSongQueue()
    @State private var loading = true
    @State private var error: String?
    @State private var request = UUID()
    @State private var forceRefresh = false
    @State private var filter = ""
    @FocusState private var filterFocused: Bool
    @ObservedObject private var api = ImunServerAPI.shared
    @Environment(\.colorScheme) private var colorScheme
    @State private var loadedScope: String?
    private var filterTerm: String {
        filter.trimmingCharacters(in: .whitespacesAndNewlines)
    }
    private var visible: ImunSongQueue {
        guard !filterTerm.isEmpty else { return queue }
        // Match playlist search: title, artist and album, with
        // diacritic folding. Album-only matches were invisible
        // here while the platform playlist page found them.
        return ImunSongQueue(queue.songs.filter {
            $0.title.localizedStandardContains(filterTerm)
                || $0.subtitle.localizedStandardContains(filterTerm)
                || ($0.metadata["album"] ?? "").localizedStandardContains(filterTerm)
                || ($0.metadata["artists"] ?? "").localizedStandardContains(filterTerm)
        })
    }
    var body: some View {
        // visible re-filtered the whole queue on every access
        // (play, shuffle, empty check, rows).
        let visibleQueue = visible
        return ScrollView {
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
                if queue.songs.isEmpty && loading { ProgressView().padding() }
                else if queue.songs.isEmpty, let error {
                    Text(error).foregroundStyle(.secondary).padding()
                    Button("重新加载") { forceRefresh = true; request = UUID() }
                        .frame(minHeight: 44).disabled(loading)
                } else if queue.songs.isEmpty {
                    Text("当前暂无可读取的公开曲目，仍可收藏歌单。")
                        .font(.subheadline).foregroundStyle(.secondary).padding()
                    Button("重新加载") { forceRefresh = true; request = UUID() }
                        .frame(minHeight: 44).disabled(loading)
                } else {
                    if let error {
                        HStack(spacing: 12) {
                            Text(error).font(.subheadline).foregroundStyle(.secondary)
                            if !loading {
                                Button("重试") { forceRefresh = true; request = UUID() }
                                    .font(.subheadline).frame(minHeight: 44)
                            }
                        }.padding(.horizontal, Theme.Layout.contentInset)
                    } else if loading {
                        ProgressView().padding(.top, 4)
                    }
                    HStack(spacing: 12) {
                        // With a filter active the buttons act on the
                        // rows on screen, not the whole playlist
                        // behind them; the label says which.
                        Button { visibleQueue.play() } label: {
                            Label(filterTerm.isEmpty ? "播放全部" : "播放筛选结果", systemImage: "play.fill")
                                .font(.body.weight(.semibold))
                                .foregroundStyle(Theme.Mono.background(colorScheme))
                                .frame(maxWidth: .infinity, minHeight: 44)
                                .background(Color.primary, in: Capsule())
                                .contentShape(Capsule())
                        }
                        .buttonStyle(.plain)
                        .disabled(visibleQueue.songs.isEmpty)
                        .opacity(visibleQueue.songs.isEmpty ? 0.35 : 1)
                        Button { ImunSongQueue(visibleQueue.songs.shuffled()).play() } label: {
                            Label("随机播放", systemImage: "shuffle")
                                .font(.body.weight(.medium))
                                .foregroundStyle(.primary)
                                .frame(maxWidth: .infinity, minHeight: 44)
                                .overlay(Capsule().strokeBorder(
                                    Theme.Mono.hairline(colorScheme), lineWidth: 1))
                                .contentShape(Capsule())
                        }
                        .buttonStyle(.plain)
                        .disabled(visibleQueue.songs.isEmpty)
                        .opacity(visibleQueue.songs.isEmpty ? 0.35 : 1)
                    }.padding(.horizontal, Theme.Layout.contentInset)
                    // A loaded playlist needs a refresh entry too:
                    // songs added on the platform were invisible
                    // until every cache layer expired on its own.
                    Button(item.kind == "radio" ? "刷新电台曲目" : "刷新歌单") {
                        forceRefresh = true; request = UUID()
                    }
                    .frame(minHeight: 44).disabled(loading)
                    .padding(.top, 2)
                    HStack(spacing: 8) {
                        Image(systemName: "magnifyingglass").foregroundStyle(.secondary)
                        TextField(item.kind == "radio" ? "在电台中搜索" : "在歌单中搜索", text: $filter)
                            .textFieldStyle(.plain).autocorrectionDisabled()
                            .submitLabel(.search)
                            #if os(iOS)
                            .textInputAutocapitalization(.never)
                            #endif
                            .focused($filterFocused)
                            .onSubmit { filterFocused = false }
                            .accessibilityLabel(item.kind == "radio" ? "在电台中搜索" : "在歌单中搜索")
                        if !filter.isEmpty {
                            Button { filter = "" } label: {
                                Image(systemName: "xmark.circle.fill")
                                    .foregroundStyle(.secondary)
                                    .frame(width: 44, height: 44).contentShape(Rectangle())
                            }.buttonStyle(.plain).accessibilityLabel("清除筛选")
                        }
                    }
                    .padding(.leading, 16).padding(.trailing, filter.isEmpty ? 16 : 4)
                    .frame(minHeight: 48)
                    .background(Theme.Mono.fill(colorScheme),
                                in: RoundedRectangle(cornerRadius: 12))
                    .padding(Theme.Layout.contentInset)
                    if visibleQueue.songs.isEmpty {
                        Text("没有匹配「\(filter)」的歌曲")
                            .font(.subheadline).foregroundStyle(.secondary)
                            .frame(maxWidth: .infinity).padding()
                    } else {
                        ImunSongRows(queue: visibleQueue)
                    }
                }
                PlayerClearanceSpacer()
            }
        }
        .scrollDismissesKeyboard(.interactively)
        .monoPageBackground()
        .navigationTitle(item.kind == "radio" ? "电台" : "歌单")
        #if os(iOS)
        .navigationBarTitleDisplayMode(.inline)
        #endif
        .task(id: "\(request)|\(api.tokenRevision)") {
            let id = request
            let force = forceRefresh
            forceRefresh = false
            let scope = ImunCatalogSnapshotStore.currentScope
            if loadedScope != scope {
                loadedScope = scope
                // Offline cold start: last-known songs (playable
                // from the offline cache) instead of an error page.
                queue = ImunSongQueue(
                    ImunCatalogSnapshotStore.playlist(key: item.key, scope: scope))
            }
            error = nil
            loading = true
            defer { if id == request { loading = false } }
            do {
                let detail = try await ImunServerAPI.shared.playlist(item, force: force)
                guard id == request, !Task.isCancelled,
                      ImunCatalogSnapshotStore.currentScope == scope else { return }
                queue = ImunSongQueue(detail.items)
                ImunCatalogSnapshotStore.savePlaylist(detail.items, key: item.key, scope: scope)
            } catch {
                if id == request && !Task.isCancelled {
                    // A failed refresh keeps the songs on screen;
                    // it used to replace the whole list with the
                    // error even though the queue was still loaded.
                    self.error = queue.songs.isEmpty
                        ? error.localizedDescription
                        : "离线显示上次内容 · \(error.localizedDescription)"
                }
            }
        }
    }
}

@MainActor
private struct ImunPublicModes: View {
    var refreshID: UUID? = nil
    @State private var modes: [ImunServerAPI.Mode] = []
    @State private var selected: String?
    @State private var pending: String?
    @State private var task: Task<Void, Never>?
    @State private var recent: [String] = []
    // Persisted served ring per mode: @State alone reset on app
    // relaunch / view recreation, so familiar mode replayed the
    // same opening batch every session (2026-12-21).
    private func loadRecent(_ modeID: String) -> [String] {
        UserDefaults.standard.stringArray(
            forKey: "imun.modeRecent.\(modeID)") ?? []
    }
    private func saveRecent(_ modeID: String, _ keys: [String]) {
        UserDefaults.standard.set(Array(keys.suffix(300)),
            forKey: "imun.modeRecent.\(modeID)")
    }
    @State private var generation = UUID()
    @State private var failed = false
    /// Distinguishes "still loading" from "loaded, server returned no
    /// modes": the latter used to spin forever on the empty array.
    @State private var loaded = false
    @State private var forceRefresh = false
    @State private var reload = UUID()
    @ObservedObject private var api = ImunServerAPI.shared
    @State private var loadedScope: String?
    @ScaledMetric(relativeTo: .subheadline) private var tileSize: CGFloat = 98

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            if failed && !modes.isEmpty {
                Button("模式刷新失败，离线显示上次内容，点此重试") {
                    forceRefresh = true; reload = UUID()
                }
                .font(.subheadline).foregroundStyle(.secondary)
                .padding(.horizontal, Theme.Layout.contentInset)
            }
            if failed && modes.isEmpty {
                Button("模式加载失败，点此重试") { loaded = false; forceRefresh = true; reload = UUID() }
                    .padding(.horizontal, Theme.Layout.contentInset)
            } else if !loaded && modes.isEmpty { ProgressView().frame(maxWidth: .infinity) }
            else if modes.isEmpty {
                HStack(spacing: 12) {
                    Text("暂无可用模式").font(.subheadline).foregroundStyle(.secondary)
                    Button("重试") { loaded = false; forceRefresh = true; reload = UUID() }
                        .font(.subheadline)
                }.padding(.horizontal, Theme.Layout.contentInset)
            }
            else {
                ScrollView(.horizontal, showsIndicators: false) {
                    LazyHStack(spacing: 10) {
                        ForEach(modes) { mode in
                            ListeningModeTile(title: mode.title, icon: icon(mode.id), isSelected: selected == mode.id,
                                              isPending: pending == mode.id) { play(mode) }
                                .frame(width: tileSize, height: tileSize)
                        }
                    }.padding(.horizontal, Theme.Layout.contentInset)
                }
            }
        }
        .onChange(of: refreshID) { _ in
            forceRefresh = true
            reload = UUID()
        }
        .task(id: "\(reload)|\(api.tokenRevision)") {
            let force = forceRefresh
            forceRefresh = false
            failed = false
            let scope = ImunCatalogSnapshotStore.currentScope
            if loadedScope != scope {
                loadedScope = scope
                modes = ImunCatalogSnapshotStore.modes(scope: scope)
                if !modes.isEmpty { loaded = true }
            }
            do {
                let fresh = try await ImunServerAPI.shared.modes(force: force)
                guard !Task.isCancelled,
                      ImunCatalogSnapshotStore.currentScope == scope else { return }
                modes = fresh
                loaded = true
                ImunCatalogSnapshotStore.saveModes(fresh, scope: scope)
            } catch {
                if !Task.isCancelled {
                    // Keep showing last-known modes on a failed
                    // refresh instead of replacing them with a
                    // retry button.
                    failed = true
                    if !modes.isEmpty { loaded = true }
                }
            }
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
                // The first batch is one upstream page (6 songs)
                // for a fast first sound; if recent/current
                // filtering empties it (restarted server handing
                // back the opening batch), draw once more -- the
                // server session has advanced -- instead of
                // toasting with nothing played.
                var songs = try await ImunServerAPI.shared.modeSongs(mode)
                guard generation == id, !Task.isCancelled else { return }
                let current = PlayerService.shared.currentTrack
                // First batch: drop the playing song and every recent
                // mode start, then shuffle what is left. The server
                // session already filters its seen ring, but a restarted
                // server can hand back the opening batch again; playing
                // it in the same order from the same first song is the
                // repeat this guards against. No fallback to a recent
                // song: an all-recent batch means ask again, not replay.
                recent = loadRecent(mode.id)
                let recentKeys = Set(recent)
                let currentID = current?.platformSong?.lxPlatformID
                let currentName = current?.name
                let currentArtist = current?.artistNames
                let eligibleSongs: ([ImunCatalogItem]) -> [ImunCatalogItem] = { batch in
                    var seenKeys = Set<String>()
                    return batch.filter { item in
                        seenKeys.insert(item.key).inserted &&
                        !recentKeys.contains(item.key) &&
                        item.id != currentID &&
                        (item.title != currentName || item.subtitle != currentArtist)
                    }.shuffled()
                }
                var eligible = eligibleSongs(songs)
                if eligible.isEmpty {
                    songs = try await ImunServerAPI.shared.modeSongs(mode)
                    guard generation == id, !Task.isCancelled else { return }
                    eligible = eligibleSongs(songs)
                }
                if eligible.isEmpty {
                    // Pool exhausted against the 300-song ring:
                    // replaying the least-recent batch beats
                    // toasting with nothing played.
                    eligible = songs.filter { $0.id != currentID }.shuffled()
                }
                guard let start = eligible.first else {
                    ToastCenter.shared.show("暂无其他推荐歌曲，请稍后再试")
                    return
                }
                recent = Array((recent + eligible.map(\.key)).suffix(300))
                saveRecent(mode.id, recent)
                ImunSongQueue(eligible).play()
                selected = mode.id
                #if os(iOS)
                // A mode queue is one modeSongs batch; hand it to the
                // continuation watcher so playback refills near the tail
                // instead of ending with the batch. Recent starts plus
                // this batch seed the watcher's served ring so refills
                // never re-append either.
                ImunModeContinuation.shared.start(mode: mode,
                                                  queueTrackIDs: PlayerService.shared.queue.map(\.id),
                                                  recentKeys: recent)
                #endif
            } catch { if generation == id && !Task.isCancelled { ToastCenter.shared.show(error.localizedDescription) } }
        }
    }
}

#if os(iOS)
/// Keeps a listening-mode queue endless on iOS: one modeSongs batch is a
/// finite queue, so when playback gets near its tail this watcher pulls
/// the next batch for the same mode and appends it. It lives outside the
/// home view (leaving the page must not end the mode) and stops as soon
/// as the queue it owns is replaced — a different playlist, search queue
/// or FM session never gets mode songs appended to it.
@MainActor
private final class ImunModeContinuation {
    static let shared = ImunModeContinuation()

    private var mode: ImunServerAPI.Mode?
    /// Track IDs of the owned queue in queue order, including every
    /// appended batch. The live queue must keep this exact prefix;
    /// anything else means the user started something else.
    private var expectedQueueIDs: [Int] = []
    /// Catalog keys already served in this mode session (recent starts,
    /// the first batch, every appended refill), oldest first. Refills
    /// filter against this ring as well as the live queue: the queue
    /// alone misses songs the user skipped past or that fell out of it.
    private var recentKeys: [String] = []
    private var refillTask: Task<Void, Never>?
    private var cancellables: Set<AnyCancellable> = []
    private var consecutiveFailures = 0

    private init() {
        let player = PlayerService.shared
        // @Published emits before the property settles, so the check
        // runs on the emitted values, not on the player's properties.
        player.$currentIndex
            .combineLatest(player.$queue, player.$playNextList)
            .receive(on: DispatchQueue.main)
            .sink { [weak self] values in
                self?.checkTail(currentIndex: values.0, queueIDs: values.1.map(\.id),
                                playNextCount: values.2.count)
            }
            .store(in: &cancellables)
    }

    func start(mode: ImunServerAPI.Mode, queueTrackIDs: [Int], recentKeys: [String]) {
        refillTask?.cancel()
        refillTask = nil
        self.mode = mode
        expectedQueueIDs = queueTrackIDs
        self.recentKeys = Array(recentKeys.suffix(300))
        consecutiveFailures = 0
        let player = PlayerService.shared
        checkTail(currentIndex: player.currentIndex, queueIDs: player.queue.map(\.id),
                  playNextCount: player.playNextList.count)
    }

    private func stop() {
        mode = nil
        expectedQueueIDs = []
        recentKeys = []
        refillTask?.cancel()
        refillTask = nil
    }

    private func ownsQueue(_ queueIDs: [Int]) -> Bool {
        // Membership, not exact prefix: removing or reordering upcoming
        // rows is still this mode's queue, and used to silently end the
        // endless refill. A replaced queue contains songs this session
        // never served; the current track must also be one of ours.
        guard !expectedQueueIDs.isEmpty, !queueIDs.isEmpty,
              let currentID = PlayerService.shared.currentTrack?.id else { return false }
        let expected = Set(expectedQueueIDs)
        return expected.contains(currentID) && queueIDs.allSatisfy(expected.contains)
    }

    private func checkTail(currentIndex: Int, queueIDs: [Int], playNextCount: Int) {
        guard let mode, refillTask == nil else { return }
        let player = PlayerService.shared
        guard !player.isFMMode, ownsQueue(queueIDs) else { stop(); return }
        let remaining = queueIDs.count - currentIndex - 1 + playNextCount
        // A stale index past the queue end made remaining negative
        // and refilled against a queue position that does not exist.
        guard currentIndex >= 0, currentIndex < queueIDs.count,
              remaining <= 3 else { return }
        refillTask = Task { @MainActor [weak self] in
            guard let self else { return }
            await self.performRefill(mode)
            self.refillTask = nil
            let player = PlayerService.shared
            self.checkTail(currentIndex: player.currentIndex, queueIDs: player.queue.map(\.id),
                           playNextCount: player.playNextList.count)
        }
    }

    private func performRefill(_ mode: ImunServerAPI.Mode) async {
        let player = PlayerService.shared
        do {
            let songs = try await ImunServerAPI.shared.modeSongs(mode)
            guard !Task.isCancelled, self.mode?.id == mode.id,
                  ownsQueue(player.queue.map(\.id)) else { return }
            let existing = Set(player.queue.map(\.id) + player.playNextList.map(\.id))
            // Filter against both the served ring and the live queue.
            // There is deliberately no same-batch replay fallback: an
            // all-known batch throws into the backoff below, and the
            // server session has already advanced, so the retry draws a
            // different batch instead of reshuffling this one.
            let served = Set(recentKeys)
            let batch = ImunSongQueue(songs.filter { !served.contains($0.key) })
            let fresh = zip(batch.songs, batch.tracks).filter { !existing.contains($0.1.id) }
            let appended = Array(fresh.prefix(30))
            guard !appended.isEmpty else { throw URLError(.badServerResponse) }
            player.appendToQueue(appended.map { $0.1 })
            recentKeys = Array((recentKeys + appended.map { $0.0.key }).suffix(300))
            UserDefaults.standard.set(recentKeys,
                forKey: "imun.modeRecent.\(mode.id)")
            // Resync to whatever the append actually landed. Ownership was
            // checked synchronously above and appendToQueue only appends,
            // so the live queue is ours including the fresh tail (which
            // ownsQueue would reject until it is recorded here).
            expectedQueueIDs = player.queue.map(\.id)
            consecutiveFailures = 0
        } catch {
            guard !Task.isCancelled, self.mode?.id == mode.id else { return }
            consecutiveFailures += 1
            // Stop for real at the cap: returning here let the wrapper's
            // tail check immediately start another refill, hammering
            // modeSongs in a tight loop with no backoff.
            guard consecutiveFailures < 5 else { stop(); return }
            // Back off inside the refill task so a failing server is not
            // hammered on every track change; the wrapper re-checks the
            // tail afterwards and retries while songs remain.
            try? await Task.sleep(for: .seconds(30))
        }
    }
}
#endif

/// Current-track identity for song rows, subscribed narrowly:
/// observing the whole player would re-render every row on each
/// progress tick.
@MainActor
final class ImunPlayingState: ObservableObject {
    @Published private(set) var trackID: Int?
    @Published private(set) var isPlaying = false
    private var cancellables: Set<AnyCancellable> = []

    init() {
        let player = PlayerService.shared
        trackID = player.currentTrack?.id
        isPlaying = player.isPlaying
        player.$currentTrack.map { $0?.id }.removeDuplicates()
            .receive(on: DispatchQueue.main)
            .sink { [weak self] in self?.trackID = $0 }
            .store(in: &cancellables)
        player.$isPlaying.removeDuplicates()
            .receive(on: DispatchQueue.main)
            .sink { [weak self] in self?.isPlaying = $0 }
            .store(in: &cancellables)
    }
}

/// Shared m:ss duration text for catalog song rows.
func imunDurationText(_ durationMS: Int) -> String {
    // Same shape as Formatters.duration, hours included: a
    // 90-minute mix read "90:00" here and "1:30:00" elsewhere.
    Formatters.duration(TimeInterval(max(0, durationMS)) / 1000)
}
