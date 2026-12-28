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
            .padding(.top, TVLayout.isTV ? 24 : 12)
        }
        .monoPageBackground()
        .appRootNavigationTitle(String(localized: "推荐"))
        .tvRefreshable {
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
    /// Measured so the loading placeholder can reserve the exact
    /// shelf height; seeded with a TV/phone width so the first
    /// frame does not jump when the measurement lands.
    @State private var availableWidth: CGFloat = TVLayout.isTV ? 1920 : 393
    /// Same geometry ImunCardRow lays out with, so swapping the
    /// spinner for the shelf moves nothing below it.
    private var shelfHeight: CGFloat {
        let rowCount = TVLayout.isTV ? 1 : 2
        let spacing: CGFloat = TVLayout.isTV ? 24 : 10
        let side = min(TVLayout.cardSize,
                       max(1, (availableWidth - 2 * TVLayout.contentInset - 3 * spacing) / 4))
        let cardHeight = side + (TVLayout.isTV ? 76 : 38) + 6
        return cardHeight * CGFloat(rowCount)
            + spacing * CGFloat(rowCount - 1)
            + TVLayout.shelfLiftPadding * 2
    }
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
                Button {
                    guard !loading else { return }
                    forceRefresh = true; request = UUID()
                } label: {
                    Group {
                        if loading { ProgressView() }
                        else { Image(systemName: "arrow.clockwise") }
                    }.frame(width: 44, height: 44).contentShape(Rectangle())
                }.buttonStyle(.plain).tvFocusLift()
                .accessibilityLabel(loading ? "正在刷新\(label)" : "刷新\(label)")
            }.padding(.horizontal, TVLayout.contentInset)
            if let error {
                HStack(spacing: 12) {
                    Text(error).font(.subheadline).foregroundStyle(.secondary)
                    UnauthorizedLoginButton(message: error)
                    if !loading {
                        Button { forceRefresh = true; request = UUID() } label: {
                            Text("重试").frame(minHeight: 44).contentShape(Rectangle())
                        }
                        .tvFocusLift()
                        .font(.subheadline)
                    }
                }.padding(.horizontal, TVLayout.contentInset)
            }
            if !items.isEmpty { ImunCardRow(items: items, rowCount: TVLayout.isTV ? 1 : 2) }
            else if loading {
                ProgressView().frame(maxWidth: .infinity, minHeight: shelfHeight)
            }
        }
        .background(GeometryReader { geometry in
            Color.clear.onAppear { availableWidth = geometry.size.width }
                .onChange(of: geometry.size.width) { availableWidth = $0 }
        })
        .onChange(of: refreshID) { _ in
            forceRefresh = true
            request = UUID()
        }
        .task(id: "\(request)|\(api.tokenRevision)") {
            let id = request
            let revision = api.tokenRevision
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
            // A token change restarts this task with the same
            // request id: the cancelled run's defer must not
            // clear the new run's spinner (refresh re-enabled
            // mid-load, shelf looked settled while drawing).
            defer { if id == request, revision == api.tokenRevision { loading = false } }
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
    /// 1 = single horizontal shelf (library); 2 = the recommend
    /// page's double row: four across, two down, eight a screen,
    /// scrolling sideways for the rest of the shelf.
    var rowCount: Int = 1
    /// Seeded near the real width (side is capped at cardSize on
    /// TV) so cards do not start 1pt wide and jump on measure.
    @State private var availableWidth: CGFloat = TVLayout.isTV ? 1920 : 393
    @ScaledMetric(relativeTo: .caption) private var titleHeight: CGFloat = TVLayout.isTV ? 76 : 38
    private var spacing: CGFloat { TVLayout.isTV ? 24 : 10 }
    /// Four across on a phone; capped at the shared card size so
    /// iPad/Mac shelves do not balloon to quarter-window covers.
    private var side: CGFloat {
        min(TVLayout.cardSize,
            max(1, (availableWidth - 2 * TVLayout.contentInset - 3 * spacing) / 4))
    }
    @ObservedObject private var favorites = ImunFavoritesStore.shared
    @Environment(\.openLogin) private var openLogin
    @Environment(\.colorScheme) private var colorScheme

    /// Double-row columns in reading order: each screenful of
    /// eight lays out 1-4 on top, 5-8 below, so the columns are
    /// (1,5) (2,6) (3,7) (4,8); a short final screenful keeps
    /// its top row full and pads the missing bottom cells.
    private var columns: [[ImunCatalogItem?]] {
        var result: [[ImunCatalogItem?]] = []
        var start = 0
        while start < items.count {
            let chunk = Array(items[start..<min(start + 8, items.count)])
            let topCount = min(4, chunk.count)
            for column in 0..<topCount {
                let bottom = column + 4 < chunk.count ? chunk[column + 4] : nil
                result.append([chunk[column], bottom])
            }
            start += 8
        }
        return result
    }

    private var cardHeight: CGFloat { side + titleHeight + 6 }

    var body: some View {
        ScrollView(.horizontal, showsIndicators: false) {
            if rowCount > 1 {
                LazyHStack(alignment: .top, spacing: spacing) {
                    ForEach(Array(columns.enumerated()), id: \.offset) { _, column in
                        VStack(alignment: .leading, spacing: spacing) {
                            ForEach(Array(column.enumerated()), id: \.offset) { _, item in
                                if let item { card(item) }
                                else {
                                    Color.clear.frame(width: side, height: cardHeight)
                                        .accessibilityHidden(true)
                                }
                            }
                        }
                    }
                }
                .padding(.horizontal, TVLayout.contentInset)
                .padding(.vertical, TVLayout.shelfLiftPadding)
            } else {
                LazyHStack(alignment: .top, spacing: spacing) {
                    ForEach(items, id: \.key) { item in card(item) }
                }
                .padding(.horizontal, TVLayout.contentInset)
                .padding(.vertical, TVLayout.shelfLiftPadding)
            }
        }
        // Left/right moves card to card and scrolls the shelf;
        // up/down leaves to the neighbouring section. Vertical
        // room + clip off so the focus lift is not cut.
        .tvFocusSection()
        .compatScrollClipDisabled()
        .frame(height: cardHeight * CGFloat(rowCount)
               + spacing * CGFloat(rowCount - 1)
               + TVLayout.shelfLiftPadding * 2, alignment: .top)
        .background(GeometryReader { geometry in
            Color.clear.onAppear { availableWidth = geometry.size.width }
                .onChange(of: geometry.size.width) { availableWidth = $0 }
        })
    }

    private func card(_ item: ImunCatalogItem) -> some View {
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
                Text(item.title).font(TVLayout.isTV ? .headline : .caption.weight(.medium))
                    .lineLimit(2).multilineTextAlignment(.leading)
                    .frame(width: side, height: titleHeight,
                           alignment: .topLeading)
            }.frame(width: side)
        }
        .buttonStyle(.plain)
        .tvFocusLift()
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
            // Guard, never .disabled: disabling the focused button
            // mid-save drops tvOS focus to nowhere.
            guard !saving, !favorites.isLoading else { return }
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
        .buttonStyle(.plain).tvFocusLift()
        .opacity(saving || favorites.isLoading ? 0.45 : 1)
        .accessibilityLabel(saved ? "取消收藏\(item.title)" : "收藏\(item.title)到 imun")
    }
}

/// Song row content; a separate view so \.isFocused (set on the
/// focused Button's label subtree) can paint the tvOS focus
/// platter: light fill plus an ink stroke, monochrome like the
/// rest of imun. The heart at the row end is the TV favourite
/// marker (no save-button focus stop there); long-press收藏
/// is announced through the Button's accessibility hint.
private struct ImunSongRowLabel: View {
    let item: ImunCatalogItem
    let isCurrent: Bool
    let isPlaying: Bool
    let isFavorite: Bool
    @Environment(\.isFocused) private var isFocused

    var body: some View {
        HStack(spacing: 10) {
            CachedAsyncImage(url: item.coverURL.resizedImageURL(128))
                .frame(width: TVLayout.isTV ? 72 : 46, height: TVLayout.isTV ? 72 : 46)
                .clipShape(RoundedRectangle(cornerRadius: 7, style: .continuous))
            VStack(alignment: .leading, spacing: 5) {
                Text(item.title)
                    .font(TVLayout.isTV ? .title3.weight(isCurrent ? .bold : .semibold)
                          : .body.weight(isCurrent ? .semibold : .medium))
                    .foregroundStyle(.primary)
                    .lineLimit(1)
                HStack(spacing: 6) {
                    Text(item.platformName).font(.caption2.weight(.medium))
                        .foregroundStyle(.secondary).fixedSize()
                    Text(item.subtitle)
                        .font(TVLayout.isTV ? .subheadline : .caption)
                        .foregroundStyle(.secondary).lineLimit(1)
                }
            }
            Spacer(minLength: 0)
            if isCurrent {
                Image(systemName: isPlaying
                      ? "speaker.wave.2.fill" : "pause.fill")
                    .font(.caption).foregroundStyle(.primary)
                    .accessibilityHidden(true)
            }
            if let duration = item.durationMS, duration > 0 {
                Text(imunDurationText(duration))
                    .font((TVLayout.isTV ? Font.subheadline : Font.caption).monospacedDigit())
                    .foregroundStyle(.secondary)
            }
            if TVLayout.isTV {
                Image(systemName: isFavorite ? "heart.fill" : "heart")
                    .font(.title3)
                    .foregroundStyle(isFavorite ? Color.primary : Color.secondary)
                    .accessibilityHidden(true)
            }
        }
        .padding(.horizontal, TVLayout.isTV ? 20 : 0)
        .padding(.vertical, TVLayout.isTV ? 14 : 0)
        .background {
            if TVLayout.isTV {
                RoundedRectangle(cornerRadius: 16, style: .continuous)
                    .fill(Color.primary.opacity(isFocused ? 0.14 : 0))
            }
        }
        .overlay {
            if TVLayout.isTV {
                RoundedRectangle(cornerRadius: 16, style: .continuous)
                    .strokeBorder(Theme.accentDeep.opacity(isFocused ? 1 : 0),
                                  lineWidth: 5)
            }
        }
        .contentShape(Rectangle())
    }
}

@MainActor
struct ImunSongRows: View {
    let queue: ImunSongQueue
    /// Playback entry override (the radio page hands its queue
    /// to the endless-feed coordinator so the tail refills);
    /// nil keeps the plain finite-queue play.
    var playAction: ((ImunCatalogItem) -> Void)? = nil
    @ObservedObject private var favorites = ImunFavoritesStore.shared
    @StateObject private var playing = ImunPlayingState()
    @Environment(\.openLogin) private var openLogin
    @State private var addToPlaylistTrack: Track?

    var body: some View {
        // One focus section for the whole list: a section per row
        // made up/down re-enter each row as its own island.
        VStack(spacing: 0) {
            ForEach(queue.songs, id: \.key) { item in
                HStack(spacing: 4) {
                    Button { play(item) } label: {
                        ImunSongRowLabel(item: item, isCurrent: isCurrent(item),
                                         isPlaying: playing.isPlaying,
                                         isFavorite: favorites.contains(item))
                    }
                    .buttonStyle(.plain)
                    .tvFocusLift()
                    // On the Button itself, not the row container:
                    // long-press Select must reach the focused row.
                    .contextMenu { rowMenuItems(item) }
                    .accessibilityLabel(isCurrent(item)
                        ? "\(playing.isPlaying ? "正在播放" : "已暂停")：\(item.title)，\(item.subtitle)"
                        : "\(item.title)，\(item.subtitle)")
                    .accessibilityHint(favorites.contains(item)
                        ? "长按可取消收藏" : "长按可收藏到 imun")
                    #if !os(tvOS)
                    ImunSaveButton(item: item)
                    #endif
                }
                .padding(.leading, TVLayout.contentInset)
                .padding(.trailing, TVLayout.isTV ? 48 : 10)
                .padding(.vertical, TVLayout.isTV ? 6 : 7)
            }
        }
        .tvFocusSection()
        .sheet(item: $addToPlaylistTrack) { track in
            ImunPersonalLists(track: track)
        }
    }

    @ViewBuilder
    private func rowMenuItems(_ item: ImunCatalogItem) -> some View {
        Button("播放") { play(item) }
        Button(favorites.contains(item) ? "取消收藏" : "收藏到 imun") {
            guard ImunServerAPI.shared.isLoggedIn else { openLogin(); return }
            Task {
                do { try await favorites.toggle(item) }
                catch is CancellationError { return }
                catch { ToastCenter.shared.show(error.localizedDescription) }
            }
        }
        .disabled(favorites.isLoading)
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

    private func play(_ item: ImunCatalogItem) {
        if let playAction { playAction(item) } else { queue.play(item) }
    }

    private func isCurrent(_ item: ImunCatalogItem) -> Bool {
        playing.trackID != nil && playing.trackID == queue.trackIDByKey[item.key]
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
    @Namespace private var pageFocusNamespace
    @ObservedObject private var api = ImunServerAPI.shared
    @Environment(\.colorScheme) private var colorScheme
    @State private var loadedScope: String?
    private var filterTerm: String {
        filter.trimmingCharacters(in: .whitespacesAndNewlines)
    }
    /// Play / shuffle / refresh. The shared mono row's pressable
    /// buttons have no tvOS focus platter, so the TV gets the same
    /// three capsules with focus lift, a focus section, and Play as
    /// the page's preferred default focus.
    @ViewBuilder
    private func playlistActions(_ visibleQueue: ImunSongQueue) -> some View {
        #if os(tvOS)
        HStack(spacing: 16) {
            Button {
                // Guard, never .disabled: an empty filter result
                // must not drop focus off the preferred button.
                guard !visibleQueue.songs.isEmpty else { return }
                playQueue(visibleQueue)
            } label: {
                Label(filterTerm.isEmpty ? "播放全部" : "播放筛选结果", systemImage: "play.fill")
                    .font(.headline)
                    .foregroundStyle(Theme.Mono.background(colorScheme))
                    .frame(maxWidth: .infinity, minHeight: 64)
                    .background(Color.primary, in: Capsule())
                    .contentShape(Capsule())
            }
            .buttonStyle(.plain)
            .tvFocusLift()
            .tvDefaultFocus(in: pageFocusNamespace)
            .opacity(visibleQueue.songs.isEmpty ? 0.35 : 1)
            Button {
                guard !visibleQueue.songs.isEmpty else { return }
                playQueue(ImunSongQueue(visibleQueue.songs.shuffled()))
            } label: {
                Label("随机播放", systemImage: "shuffle")
                    .font(.headline)
                    .foregroundStyle(.primary)
                    .frame(maxWidth: .infinity, minHeight: 64)
                    .background(Theme.Mono.fill(colorScheme), in: Capsule())
                    .contentShape(Capsule())
            }
            .buttonStyle(.plain)
            .tvFocusLift()
            .opacity(visibleQueue.songs.isEmpty ? 0.35 : 1)
            Button {
                guard !loading else { return }
                forceRefresh = true; request = UUID()
            } label: {
                Group {
                    if loading { ProgressView() }
                    else {
                        Image(systemName: "arrow.clockwise")
                            .font(.title3.weight(.medium))
                            .foregroundStyle(.primary)
                    }
                }
                .frame(width: 64, height: 64)
                .background(Theme.Mono.fill(colorScheme), in: Circle())
                .contentShape(Circle())
            }
            .buttonStyle(.plain)
            .tvFocusLift()
            .accessibilityLabel(loading ? "正在刷新" : (item.kind == "radio" ? "刷新电台曲目" : "刷新歌单"))
        }
        .frame(maxWidth: 760, alignment: .leading)
        .tvFocusSection()
        #else
        MonoPlaylistActions(
            playTitle: filterTerm.isEmpty ? "播放全部" : "播放筛选结果",
            playEnabled: !visibleQueue.songs.isEmpty,
            onPlay: { playQueue(visibleQueue) },
            onShuffle: {
                playQueue(ImunSongQueue(visibleQueue.songs.shuffled()))
            },
            refreshLabel: item.kind == "radio" ? "刷新电台曲目" : "刷新歌单",
            isRefreshing: loading,
            onRefresh: { forceRefresh = true; request = UUID() }
        )
        #endif
    }

    /// A radio detail is one feed batch (the server draws a
    /// fresh page per request), not a finite playlist: playing
    /// it as a plain queue stranded the listener at the batch
    /// tail ("已经是最后一首了" after a handful of swipes, no
    /// refill request ever sent). Unfiltered radio playback
    /// goes through the endless-feed coordinator, which refills
    /// the tail like a listening mode. A filtered subset stays
    /// finite: refilling it with unfiltered radio songs would
    /// break the filter the listener asked for.
    private func playQueue(_ queue: ImunSongQueue,
                           startAt song: ImunCatalogItem? = nil) {
        if FeedContinuationPlan.isEndlessRadio(
            kind: item.kind, filterIsEmpty: filterTerm.isEmpty) {
            ImunModeContinuation.shared.playRadio(item, queue: queue,
                                                  startAt: song)
        } else {
            queue.play(song)
        }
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
                HStack(alignment: .top, spacing: TVLayout.isTV ? 40 : 14) {
                    CachedAsyncImage(url: item.coverURL.resizedImageURL(640))
                        .frame(width: TVLayout.isTV ? 300 : 92, height: TVLayout.isTV ? 300 : 92)
                        .clipShape(RoundedRectangle(cornerRadius: TVLayout.isTV ? 24 : 12))
                    VStack(alignment: .leading, spacing: TVLayout.isTV ? 16 : 6) {
                        Text(item.title)
                            .font(TVLayout.isTV ? .system(size: 48, weight: .bold) : .headline)
                            .foregroundStyle(.primary).lineLimit(3)
                        Text(item.platformName)
                            .font(TVLayout.isTV ? .title3 : .subheadline).foregroundStyle(.secondary)
                        if !loading && error == nil {
                            Text("当前可读 \(queue.songs.count) 首")
                                .font(TVLayout.isTV ? .title3 : .caption).foregroundStyle(.secondary)
                        }
                        if TVLayout.isTV && !queue.songs.isEmpty {
                            playlistActions(visibleQueue)
                                .padding(.top, 12)
                        }
                    }.frame(maxWidth: .infinity, alignment: .leading)
                    ImunSaveButton(item: item)
                }.padding(TVLayout.contentInset)
                if queue.songs.isEmpty && loading { ProgressView().padding() }
                else if queue.songs.isEmpty, let error {
                    Text(error).foregroundStyle(.secondary).padding()
                    UnauthorizedLoginButton(message: error)
                    Button("重新加载") {
                        guard !loading else { return }
                        forceRefresh = true; request = UUID()
                    }
                        .tvFocusLift().frame(minHeight: 44)
                } else if queue.songs.isEmpty {
                    Text("当前暂无可读取的公开曲目，仍可收藏歌单。")
                        .font(.subheadline).foregroundStyle(.secondary).padding()
                    Button("重新加载") {
                        guard !loading else { return }
                        forceRefresh = true; request = UUID()
                    }
                        .tvFocusLift().frame(minHeight: 44)
                } else {
                    if let error {
                        HStack(spacing: 12) {
                            Text(error).font(.subheadline).foregroundStyle(.secondary)
                            UnauthorizedLoginButton(message: error)
                            if !loading {
                                Button("重试") { forceRefresh = true; request = UUID() }
                                    .tvFocusLift().font(.subheadline).frame(minHeight: 44)
                            }
                        }.padding(.horizontal, TVLayout.contentInset)
                    }
                    // With a filter active the buttons act on the
                    // rows on screen, not the whole playlist
                    // behind them; the label says which. Refresh
                    // rides the same row as a circular icon: a
                    // loaded playlist needs a refresh entry too,
                    // or songs added on the platform stay
                    // invisible until every cache layer expires.
                    if !TVLayout.isTV {
                        playlistActions(visibleQueue)
                        .padding(.horizontal, TVLayout.contentInset)
                    }
                    HStack(spacing: 8) {
                        Image(systemName: "magnifyingglass").foregroundStyle(.secondary)
                        TextField(item.kind == "radio" ? "在电台中搜索" : "在歌单中搜索", text: $filter)
                            .textFieldStyle(.plain).autocorrectionDisabled()
                            .submitLabel(.search)
                            #if os(iOS) || os(tvOS)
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
                            }.buttonStyle(.plain).tvFocusLift().accessibilityLabel("清除筛选")
                        }
                    }
                    .padding(.leading, 16).padding(.trailing, filter.isEmpty ? 16 : 4)
                    .frame(minHeight: TVLayout.isTV ? 64 : 48)
                    .background(Theme.Mono.fill(colorScheme),
                                in: RoundedRectangle(cornerRadius: 12))
                    .overlay {
                        // The plain text field has no focus platter of
                        // its own on tvOS; ring it while focused.
                        if TVLayout.isTV && filterFocused {
                            RoundedRectangle(cornerRadius: 12)
                                .strokeBorder(Theme.accentDeep, lineWidth: 5)
                        }
                    }
                    .padding(.horizontal, TVLayout.contentInset)
                    .padding(.top, 12)
                    .padding(.bottom, TVLayout.contentInset)
                    if visibleQueue.songs.isEmpty {
                        VStack(spacing: 12) {
                            Text("没有匹配「\(filter)」的歌曲")
                                .font(.subheadline).foregroundStyle(.secondary)
                            Button("清除筛选") { filter = "" }
                                .tvFocusLift().frame(minHeight: 44)
                        }
                        .frame(maxWidth: .infinity).padding()
                    } else {
                        ImunSongRows(queue: visibleQueue,
                                     playAction: { playQueue(visibleQueue, startAt: $0) })
                    }
                }
                PlayerClearanceSpacer()
            }
        }
        .tvScrollDismissesKeyboard()
        .tvFocusScope(pageFocusNamespace)
        .monoPageBackground()
        .navigationTitle(item.kind == "radio" ? "电台" : "歌单")
        #if os(iOS) || os(tvOS)
        #if !os(tvOS)
        .navigationBarTitleDisplayMode(.inline)
        #endif
        #endif
        .task(id: "\(request)|\(api.tokenRevision)") {
            let id = request
            let revision = api.tokenRevision
            let force = forceRefresh
            forceRefresh = false
            let scope = ImunCatalogSnapshotStore.currentScope
            if loadedScope != scope {
                loadedScope = scope
                // Offline cold start: last-known songs (playable
                // from the offline cache) instead of an error page.
                queue = ImunSongQueue(
                    ImunCatalogSnapshotStore.playlist(key: item.key, scope: scope))
                // Preheat the seeded head while the fresh detail
                // loads: this page never warmed, so play-all and
                // early row taps paid a cold resolve the platform
                // playlist page had already avoided.
                if !queue.tracks.isEmpty {
                    PlayerService.shared.warmPlaylistHead(queue.tracks)
                }
            }
            error = nil
            loading = true
            // Same-request token restart: see the shelf section;
            // the cancelled run must not clear the new spinner.
            defer { if id == request, revision == api.tokenRevision { loading = false } }
            do {
                let detail = try await ImunServerAPI.shared.playlist(item, force: force)
                guard id == request, !Task.isCancelled,
                      ImunCatalogSnapshotStore.currentScope == scope else { return }
                queue = ImunSongQueue(detail.items)
                ImunCatalogSnapshotStore.savePlaylist(detail.items, key: item.key, scope: scope)
                if !queue.tracks.isEmpty {
                    PlayerService.shared.warmPlaylistHead(queue.tracks)
                }
            } catch {
                if id == request && !Task.isCancelled,
                   ImunCatalogSnapshotStore.currentScope == scope {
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
    /// Selected/pending live in the shared coordinator, not in
    /// this view: @State reset on page switches (the highlight
    /// vanished while the mode kept playing, and leaving the
    /// page cancelled a mode start still fetching), and nothing
    /// cleared it when another queue, FM or an account switch
    /// took over, so the tile stayed lit for a dead mode.
    @ObservedObject private var modePlayer = ImunModeContinuation.shared
    @State private var failed = false
    /// Distinguishes "still loading" from "loaded, server returned no
    /// modes": the latter used to spin forever on the empty array.
    @State private var loaded = false
    @State private var forceRefresh = false
    @State private var reload = UUID()
    @ObservedObject private var api = ImunServerAPI.shared
    @State private var loadedScope: String?
    @ScaledMetric(relativeTo: .subheadline) private var maxTileSize: CGFloat = TVLayout.modeTileSize
    @Namespace private var modeFocusNamespace
    /// Seeded near the real width so TV tiles start at their
    /// capped size instead of phone-width and jumping.
    @State private var availableWidth: CGFloat = TVLayout.isTV ? 1920 : 393
    @Environment(\.openLogin) private var openLogin
    /// Four across, two down on a phone (eight modes a screen,
    /// matching the double-row shelves below); capped at the old
    /// tile size so iPad/Mac tiles do not balloon.
    private var tileSize: CGFloat {
        min(maxTileSize,
            max(1, (availableWidth - 2 * TVLayout.contentInset - 30) / 4))
    }
    /// Double-row columns in reading order, same as the shelves:
    /// each screenful of eight lays out 1-4 on top, 5-8 below,
    /// scrolling sideways for the rest — never a vertical grid
    /// that unfolds every mode down the page. A short final
    /// screenful keeps its top row full and pads the bottom.
    private var columns: [[ImunServerAPI.Mode?]] {
        // tvOS 效果图：模式一排大卡横滑，不双排挤占纵向焦点路径
        if TVLayout.isTV { return modes.map { [$0] } }
        var result: [[ImunServerAPI.Mode?]] = []
        var start = 0
        while start < modes.count {
            let chunk = Array(modes[start..<min(start + 8, modes.count)])
            let topCount = min(4, chunk.count)
            for column in 0..<topCount {
                let bottom = column + 4 < chunk.count ? chunk[column + 4] : nil
                result.append([chunk[column], bottom])
            }
            start += 8
        }
        return result
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            if failed && !modes.isEmpty {
                Button("模式刷新失败，离线显示上次内容，点此重试") {
                    forceRefresh = true; reload = UUID()
                }
                .tvFocusLift()
                .font(.subheadline).foregroundStyle(.secondary)
                .padding(.horizontal, TVLayout.contentInset)
            }
            if failed && modes.isEmpty {
                Button("模式加载失败，点此重试") { loaded = false; forceRefresh = true; reload = UUID() }
                    .tvFocusLift()
                    .padding(.horizontal, TVLayout.contentInset)
            } else if !loaded && modes.isEmpty {
                // Reserve the tile shelf's final height (single
                // row on TV, double row on phone) so sections
                // below do not jump when the modes land.
                ProgressView().frame(maxWidth: .infinity,
                                     minHeight: (TVLayout.isTV ? tileSize
                                                 : tileSize * 2 + 10)
                                         + TVLayout.shelfLiftPadding * 2)
            }
            else if modes.isEmpty {
                HStack(spacing: 12) {
                    Text("暂无可用模式").font(.subheadline).foregroundStyle(.secondary)
                    Button("重试") { loaded = false; forceRefresh = true; reload = UUID() }
                        .tvFocusLift()
                        .font(.subheadline)
                }.padding(.horizontal, TVLayout.contentInset)
            }
            else {
                ScrollView(.horizontal, showsIndicators: false) {
                    LazyHStack(alignment: .top, spacing: TVLayout.isTV ? 24 : 10) {
                        ForEach(Array(columns.enumerated()), id: \.offset) { _, column in
                            VStack(spacing: TVLayout.isTV ? 24 : 10) {
                                ForEach(Array(column.enumerated()), id: \.offset) { _, mode in
                                    if let mode {
                                        ListeningModeTile(title: mode.title, icon: icon(mode.id),
                                                          isSelected: modePlayer.activeModeID == mode.id,
                                                          isPending: modePlayer.pendingModeID == mode.id) {
                                            // Modes are signed-in feeds:
                                            // a guest tap goes straight
                                            // to login instead of a
                                            // doomed fetch and a toast.
                                            guard ImunServerAPI.shared.isLoggedIn else {
                                                openLogin(); return
                                            }
                                            modePlayer.play(mode, onUnauthorized: openLogin)
                                        }
                                        .frame(width: tileSize, height: tileSize)
                                        .tvDefaultFocus(mode.id == modes.first?.id,
                                                        in: modeFocusNamespace)
                                    } else {
                                        Color.clear.frame(width: tileSize, height: tileSize)
                                            .accessibilityHidden(true)
                                    }
                                }
                            }
                        }
                    }
                    .padding(.horizontal, TVLayout.contentInset)
                    .padding(.vertical, TVLayout.shelfLiftPadding)
                }
                .tvFocusSection()
                .tvFocusScope(modeFocusNamespace)
                .compatScrollClipDisabled()
                .frame(height: (!TVLayout.isTV && modes.count > 4
                       ? tileSize * 2 + 10 : tileSize)
                       + TVLayout.shelfLiftPadding * 2,
                       alignment: .top)
                .background(GeometryReader { geometry in
                    Color.clear.onAppear { availableWidth = geometry.size.width }
                        .onChange(of: geometry.size.width) { availableWidth = $0 }
                })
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
                // A previous account's loaded=true with no seed
                // for this account showed 暂无可用模式 instead of
                // the spinner while the new list was in flight,
                // and its failed banner carried over too.
                loaded = !modes.isEmpty
                failed = false
            }
            do {
                let fresh = try await ImunServerAPI.shared.modes(force: force)
                guard !Task.isCancelled,
                      ImunCatalogSnapshotStore.currentScope == scope else { return }
                modes = fresh
                loaded = true
                ImunCatalogSnapshotStore.saveModes(fresh, scope: scope)
            } catch {
                if !Task.isCancelled,
                   ImunCatalogSnapshotStore.currentScope == scope {
                    // Keep showing last-known modes on a failed
                    // refresh instead of replacing them with a
                    // retry button.
                    failed = true
                    if !modes.isEmpty { loaded = true }
                }
            }
        }
        // No onDisappear cancellation: a mode tap is a playback
        // command owned by the coordinator, so switching tabs
        // while its first batch loads must not drop it.
    }

    private func icon(_ key: String) -> Image {
        #if os(iOS) || os(tvOS)
        ListeningModeIcons.image(for: key)
        #else
        Image(systemName: "music.note")
        #endif
    }
}

/// Owns endless-feed playback end to end — a listening mode or
/// a radio station, one at a time: the entry fetch, the
/// selected/pending tile state, the per-account served ring and
/// (on iOS) the endless tail refill. One coordinator for both
/// feeds, not one each: two owners would each clear the
/// player's append-expected flag on their way out and strand
/// the other's tail. It lives outside the home view so leaving
/// the page neither cancels a start nor ends a feed, and it
/// stops as soon as the queue it owns is replaced — a different
/// playlist, search queue or FM session never gets feed songs
/// appended to it, and the tile unlights with it.
///
/// Ownership is the player's queue-session identity, not track
/// membership. Membership mistook a foreign queue built from a
/// subset of the mode's songs for the mode queue, and a
/// play-next insert playing over the mode queue (foreign current
/// track, or promoted into the queue by a reorder/shuffle
/// toggle) killed the refill for good even though playback
/// returned to the mode queue afterwards.
@MainActor
private final class ImunModeContinuation: ObservableObject {
    static let shared = ImunModeContinuation()

    @Published private(set) var activeModeID: String?
    @Published private(set) var pendingModeID: String?

    /// The feed whose queue is being refilled: a listening
    /// mode (entry fetch owned here) or a radio station (the
    /// detail page already drew the first batch; refills draw
    /// the next ones from the same radio feed).
    private enum FeedSource: Sendable {
        case mode(ImunServerAPI.Mode)
        case radio(ImunCatalogItem)

        /// Served-ring identity; the radio prefix keeps a
        /// station id from colliding with a mode id.
        var ringID: String {
            switch self {
            case .mode(let mode): return mode.id
            case .radio(let item):
                return FeedContinuationPlan.radioRingID(itemKey: item.key)
            }
        }
        var isMode: Bool {
            if case .mode = self { return true }
            return false
        }
        func fetchBatch() async throws -> [ImunCatalogItem] {
            switch self {
            case .mode(let mode):
                return try await ImunServerAPI.shared.modeSongs(mode)
            case .radio(let item):
                // Radio details are never client- or
                // server-cached: each request is the next feed
                // page from the station's server session.
                return try await ImunServerAPI.shared.playlist(item).items
            }
        }
        var stoppedToast: String {
            isMode ? "模式自动续播已停止，点模式可重试"
                   : "电台自动续播已停止，重新播放电台可重试"
        }
        var retryToast: String {
            isMode ? "模式补歌失败，正在重试" : "电台补歌失败，正在重试"
        }
    }

    private var source: FeedSource?
    /// Account the active feed was started under; a switch
    /// stops the feed instead of refilling the next account's
    /// queue or writing its served ring.
    private var scope: String?
    private var queueSessionID: UUID?
    /// Catalog keys already served in this mode session (recent
    /// starts, the first batch, every appended refill), oldest
    /// first. Refills filter against this ring as well as the
    /// live queue: the queue alone misses songs the user
    /// skipped past or that fell out of it.
    private var recentKeys: [String] = []
    private var entryTask: Task<Void, Never>?
    private var entryGeneration = UUID()
    private var refillTask: Task<Void, Never>?
    /// Identity of the refill currently allowed to land. A
    /// superseded refill (mode switch, queue replacement) used
    /// to clear the new refill's task handle on its way out and
    /// re-check the tail, spawning a second concurrent refill
    /// that appended the same draw twice.
    private var refillGeneration: UUID?
    private var consecutiveFailures = 0
    private var cancellables: Set<AnyCancellable> = []

    private init() {
        let player = PlayerService.shared
        // Delivery is async on the main queue, so checkTail
        // reads the player's settled live state; the emitted
        // snapshots of a multi-step queue replacement are stale
        // by the time they arrive and must not stop a mode that
        // was just begun on the new queue.
        player.$currentIndex
            .combineLatest(player.$queue, player.$playNextList,
                           player.$queueSessionID)
            .receive(on: DispatchQueue.main)
            .sink { [weak self] _ in self?.checkTail() }
            .store(in: &cancellables)
        // An account switch that leaves the queue in place
        // still ends the mode (scope mismatch in ownsQueue);
        // without this the tile stayed lit until the next
        // queue change happened to re-check.
        ImunServerAPI.shared.$tokenRevision
            .receive(on: DispatchQueue.main)
            .sink { [weak self] _ in self?.checkTail() }
            .store(in: &cancellables)
    }

    // MARK: - Served ring, scoped per account

    /// The ring is personal (familiar mode especially): one
    /// account's served songs must not suppress another
    /// account's, or a guest's. The pre-scope key named no
    /// account, so it is dropped rather than inherited.
    private static func recentKey(feedID: String, scope: String) -> String {
        "imun.modeRecent.\(scope).\(feedID)"
    }

    private static func loadRecent(feedID: String, scope: String) -> [String] {
        let stored = UserDefaults.standard.stringArray(
            forKey: recentKey(feedID: feedID, scope: scope)) ?? []
        return normalizedRing(stored)
    }

    private static func saveRecent(_ keys: [String], feedID: String, scope: String) {
        UserDefaults.standard.set(normalizedRing(keys),
            forKey: recentKey(feedID: feedID, scope: scope))
        UserDefaults.standard.removeObject(forKey: "imun.modeRecent.\(feedID)")
    }

    /// De-duplicated, latest occurrence wins, capped. The
    /// exhausted-pool fallback used to re-append keys already
    /// in the ring, bloating it with duplicates that pushed
    /// genuinely older songs out of the 300 cap.
    private static func normalizedRing(_ keys: [String]) -> [String] {
        var seen = Set<String>()
        var result: [String] = []
        for key in keys.reversed() where seen.insert(key).inserted {
            result.append(key)
        }
        return Array(result.reversed().suffix(300))
    }

    private static func mergedRing(_ ring: [String], adding keys: [String]) -> [String] {
        normalizedRing(ring + keys)
    }

    /// Same song under another provider carries a different
    /// catalog key and track id; title+artists is the identity
    /// that catches the duplicate inside one batch or against
    /// the live queue.
    private static func songIdentity(title: String, artists: String) -> String {
        let normalized = { (text: String) in
            text.lowercased()
                .split(whereSeparator: { $0.isWhitespace })
                .joined(separator: " ")
        }
        return normalized(title) + "\u{1}" + normalized(artists)
    }

    // MARK: - Entry

    private static func isUnauthorized(_ error: Error) -> Bool {
        if let apiError = error as? ImunAPIError {
            switch apiError {
            case .unauthorized, .serverStatus(401, _): return true
            default: break
            }
        }
        return UnauthorizedLoginButton.isUnauthorized(error.localizedDescription)
    }

    func play(_ mode: ImunServerAPI.Mode,
              onUnauthorized: (() -> Void)? = nil) {
        // A second tap on the mode already loading only burned
        // another server draw and restarted the wait.
        guard pendingModeID != mode.id else { return }
        entryTask?.cancel()
        let generation = UUID()
        entryGeneration = generation
        pendingModeID = mode.id
        let scope = ImunCatalogSnapshotStore.currentScope
        let sessionAtTap = PlayerService.shared.queueSessionID
        entryTask = Task { @MainActor [weak self] in
            guard let self else { return }
            defer {
                if self.entryGeneration == generation {
                    self.pendingModeID = nil
                    self.entryTask = nil
                }
            }
            do {
                try await self.start(mode, scope: scope,
                                     sessionAtTap: sessionAtTap,
                                     generation: generation)
            } catch {
                if self.entryGeneration == generation, !Task.isCancelled,
                   ImunCatalogSnapshotStore.currentScope == scope {
                    // An expired token is not a toast-and-retry
                    // state: retrying can never succeed signed
                    // out, so go straight to login.
                    if Self.isUnauthorized(error), let onUnauthorized {
                        onUnauthorized()
                    } else {
                        ToastCenter.shared.show(error.localizedDescription)
                    }
                }
            }
        }
    }

    /// Radio entry: the detail page already drew the first
    /// batch, so playback starts at once and this coordinator
    /// only owns the tail — checkTail draws the next batch
    /// from the same station before the queue runs out, and
    /// the player's append-expected flag keeps the swipe-up
    /// page alive at the tail while a draw is in flight.
    /// Without this the batch was a finite queue: a handful of
    /// swipes hit "已经是最后一首了" and no refill request
    /// was ever sent (2026-12-22 log: 8-song queue, prefetch
    /// list counting down 6→1, no feed request at all).
    func playRadio(_ item: ImunCatalogItem, queue: ImunSongQueue,
                   startAt song: ImunCatalogItem? = nil) {
        guard let firstTrack = queue.tracks.first else { return }
        // A mode start still fetching must not land over the
        // radio queue the listener just chose.
        entryTask?.cancel()
        entryTask = nil
        entryGeneration = UUID()
        pendingModeID = nil
        let scope = ImunCatalogSnapshotStore.currentScope
        let sessionAtTap = PlayerService.shared.queueSessionID
        let startTrack = song.flatMap { picked in
            zip(queue.songs, queue.tracks)
                .first { $0.0.key == picked.key }?.1
        } ?? firstTrack
        queue.play(song)
        let player = PlayerService.shared
        guard player.queueSessionID != sessionAtTap,
              player.currentTrack?.id == startTrack.id else {
            // Playback did not take the queue over; leave it
            // finite rather than refilling a queue we do not own.
            return
        }
        let source = FeedSource.radio(item)
        let ring = Self.mergedRing(
            Self.loadRecent(feedID: source.ringID, scope: scope),
            adding: queue.songs.map(\.key))
        Self.saveRecent(ring, feedID: source.ringID, scope: scope)
        begin(source: source, scope: scope, recentKeys: ring)
    }

    /// A start is superseded by a newer mode tap, an account
    /// switch, or the listener starting something else while
    /// the batch loaded — landing then would hijack playback
    /// they already chose. Inserts and in-queue jumps keep the
    /// session, so they do not supersede it.
    private func stillCurrent(generation: UUID, scope: String,
                              sessionAtTap: UUID) -> Bool {
        entryGeneration == generation && !Task.isCancelled
            && ImunCatalogSnapshotStore.currentScope == scope
            && PlayerService.shared.queueSessionID == sessionAtTap
    }

    private func start(_ mode: ImunServerAPI.Mode, scope: String,
                       sessionAtTap: UUID, generation: UUID) async throws {
        // The first batch is one upstream page (6 songs) for a
        // fast first sound; if recent/current filtering empties
        // it (restarted server handing back the opening batch),
        // draw once more -- the server session has advanced --
        // instead of toasting with nothing played.
        var songs = try await ImunServerAPI.shared.modeSongs(mode)
        guard stillCurrent(generation: generation, scope: scope,
                           sessionAtTap: sessionAtTap) else { return }
        let recent = Self.loadRecent(feedID: mode.id, scope: scope)
        let recentKeys = Set(recent)
        func isCurrent(_ item: ImunCatalogItem) -> Bool {
            guard let current = PlayerService.shared.currentTrack else { return false }
            return item.id == current.platformSong?.lxPlatformID
                || Self.songIdentity(title: item.title, artists: item.subtitle)
                    == Self.songIdentity(title: current.name,
                                         artists: current.artistNames)
        }
        // First batch: drop the playing song and every recent
        // mode start, then shuffle what is left. The server
        // session already filters its seen ring, but a restarted
        // server can hand back the opening batch again; playing
        // it in the same order from the same first song is the
        // repeat this guards against.
        func eligibleSongs(_ batch: [ImunCatalogItem]) -> [ImunCatalogItem] {
            var seenKeys = Set<String>()
            var seenSongs = Set<String>()
            return batch.filter { item in
                seenKeys.insert(item.key).inserted
                    && seenSongs.insert(Self.songIdentity(
                        title: item.title, artists: item.subtitle)).inserted
                    && !recentKeys.contains(item.key)
                    && !isCurrent(item)
            }.shuffled()
        }
        var eligible = eligibleSongs(songs)
        if eligible.isEmpty {
            // Second draw, raced against a short grace when the
            // first batch is playable as a least-recent fallback
            // (see ModeRedrawPlan): a slow feed no longer stacks
            // a second full wait in front of first sound. A
            // redraw error with a fallback in hand also plays
            // the fallback instead of toasting over silence.
            let hasFallback = songs.contains {
                !isCurrent($0) && $0.track() != nil
            }
            if ModeRedrawPlan.shouldRace(hasPlayableFallback: hasFallback) {
                let redrawn: [ImunCatalogItem]? =
                    await withTaskGroup(of: [ImunCatalogItem]?.self) { group in
                        group.addTask {
                            try? await ImunServerAPI.shared.modeSongs(mode)
                        }
                        group.addTask {
                            try? await Task.sleep(
                                for: .seconds(ModeRedrawPlan.graceSeconds))
                            return nil
                        }
                        defer { group.cancelAll() }
                        return await group.next() ?? nil
                    }
                guard stillCurrent(generation: generation, scope: scope,
                                   sessionAtTap: sessionAtTap) else { return }
                if let redrawn {
                    songs = redrawn
                    eligible = eligibleSongs(songs)
                }
            } else {
                songs = try await ImunServerAPI.shared.modeSongs(mode)
                guard stillCurrent(generation: generation, scope: scope,
                                   sessionAtTap: sessionAtTap) else { return }
                eligible = eligibleSongs(songs)
            }
        }
        if eligible.isEmpty {
            // Pool exhausted against the 300-song ring:
            // replaying beats toasting with nothing played, but
            // least-recent first — a plain shuffle could restart
            // on a song served minutes ago, current song
            // included under another provider.
            let servedAt = Dictionary(
                uniqueKeysWithValues: recent.enumerated().map { ($1, $0) })
            var seenKeys = Set<String>()
            var seenSongs = Set<String>()
            eligible = songs.filter { item in
                seenKeys.insert(item.key).inserted
                    && seenSongs.insert(Self.songIdentity(
                        title: item.title, artists: item.subtitle)).inserted
                    && !isCurrent(item)
            }.sorted { (servedAt[$0.key] ?? -1) < (servedAt[$1.key] ?? -1) }
        }
        guard !eligible.isEmpty else {
            ToastCenter.shared.show("暂无其他推荐歌曲，请稍后再试")
            return
        }
        // Build the playable queue before touching the ring or
        // the tile: a batch whose rows all fail to map used to
        // burn every key into recent, light the tile and hand
        // the watcher the previous queue, with nothing played.
        let queue = ImunSongQueue(eligible)
        guard let firstTrack = queue.tracks.first else {
            ToastCenter.shared.show("暂无可播放的推荐歌曲，请稍后再试")
            return
        }
        queue.play()
        let player = PlayerService.shared
        guard player.queueSessionID != sessionAtTap,
              player.currentTrack?.id == firstTrack.id else {
            ToastCenter.shared.show("暂无可播放的推荐歌曲，请稍后再试")
            return
        }
        // Only songs that actually entered the queue are
        // served; unplayable rows dropped above stay eligible
        // for a later draw.
        let ring = Self.mergedRing(recent, adding: queue.songs.map(\.key))
        Self.saveRecent(ring, feedID: mode.id, scope: scope)
        begin(source: .mode(mode), scope: scope, recentKeys: ring)
    }

    private func begin(source: FeedSource, scope: String,
                       recentKeys: [String]) {
        // Invalidate any refill of the previous feed before it
        // can land in this queue; its wrapper sees a stale
        // generation and leaves the new refill alone.
        refillTask?.cancel()
        refillTask = nil
        refillGeneration = nil
        self.source = source
        self.scope = scope
        queueSessionID = PlayerService.shared.queueSessionID
        // Tell the player this queue refills endlessly, so the
        // swipe-up page survives the tail while a refill loads.
        PlayerService.shared.setQueueAppendExpected(sessionID: queueSessionID)
        self.recentKeys = recentKeys
        activeModeID = source.isMode ? source.ringID : nil
        consecutiveFailures = 0
        checkTail()
    }

    private func stop() {
        source = nil
        scope = nil
        queueSessionID = nil
        PlayerService.shared.setQueueAppendExpected(sessionID: nil)
        recentKeys = []
        activeModeID = nil
        consecutiveFailures = 0
        refillTask?.cancel()
        refillTask = nil
        refillGeneration = nil
    }

    // MARK: - Tail refill (iOS)

    private func ownsQueue() -> Bool {
        guard source != nil, let scope, let queueSessionID else { return false }
        let player = PlayerService.shared
        return scope == ImunCatalogSnapshotStore.currentScope
            && queueSessionID == player.queueSessionID
            && !player.isFMMode
    }

    private func checkTail() {
        guard source != nil else { return }
        guard ownsQueue() else { stop(); return }
        #if os(iOS) || os(tvOS)
        guard refillTask == nil, let source, let scope,
              let queueSessionID else { return }
        let player = PlayerService.shared
        guard player.currentIndex >= 0,
              player.currentIndex < player.activeQueue.count else { return }
        let remaining = FeedContinuationPlan.remaining(
            activeCount: player.activeQueue.count,
            currentIndex: player.currentIndex,
            playNextCount: player.playNextList.count)
        guard FeedContinuationPlan.shouldRefill(remaining: remaining)
        else { return }
        let token = UUID()
        refillGeneration = token
        refillTask = Task { @MainActor [weak self] in
            guard let self else { return }
            await self.performRefill(source, scope: scope,
                                     queueSessionID: queueSessionID,
                                     token: token)
            // A superseded refill must not clear the handle of
            // the refill that replaced it or spawn another one.
            guard self.refillGeneration == token else { return }
            self.refillGeneration = nil
            self.refillTask = nil
            self.checkTail()
        }
        #endif
    }

    #if os(iOS) || os(tvOS)
    private func performRefill(_ source: FeedSource, scope: String,
                               queueSessionID: UUID, token: UUID) async {
        let player = PlayerService.shared
        func stillOwned() -> Bool {
            refillGeneration == token && self.source?.ringID == source.ringID
                && self.source?.isMode == source.isMode
                && scope == ImunCatalogSnapshotStore.currentScope
                && queueSessionID == player.queueSessionID
                && !player.isFMMode
        }
        do {
            let songs = try await source.fetchBatch()
            guard stillOwned() else { return }
            let existingIDs = Set(player.queue.map(\.id)
                + player.playNextList.map(\.id)
                + [player.currentTrack?.id].compactMap { $0 })
            // Filter against the served ring, the live queue and
            // same-song-under-another-provider duplicates. An
            // all-known batch whose songs are also all still
            // queued throws into the backoff below, and the
            // server session has already advanced, so the retry
            // draws a different batch instead of reshuffling
            // this one into duplicate queue rows.
            let served = Set(recentKeys)
            var seenSongs = Set((player.queue + player.playNextList).map {
                Self.songIdentity(title: $0.name, artists: $0.artistNames)
            })
            if let current = player.currentTrack {
                seenSongs.insert(Self.songIdentity(
                    title: current.name, artists: current.artistNames))
            }
            let batch = ImunSongQueue(songs.filter { item in
                seenSongs.insert(Self.songIdentity(
                    title: item.title, artists: item.subtitle)).inserted
            })
            let playable = zip(batch.songs, batch.tracks)
                .filter { !existingIDs.contains($0.1.id) }
            var fresh = playable.filter { !served.contains($0.0.key) }
            if fresh.isEmpty {
                // Pool exhausted against the ring: replay the
                // least-recent songs that are no longer in the
                // live queue, like the entry fallback, instead
                // of failing the refill into a terminal stop
                // while playable songs exist. Songs still in
                // the queue stay excluded above, so this never
                // duplicates a queued row.
                let servedAt = Dictionary(
                    uniqueKeysWithValues: recentKeys.enumerated().map { ($1, $0) })
                fresh = playable.sorted {
                    (servedAt[$0.0.key] ?? -1) < (servedAt[$1.0.key] ?? -1)
                }
            }
            let appended = Array(fresh.prefix(30))
            guard !appended.isEmpty else { throw URLError(.badServerResponse) }
            // appendToQueue resumes playback itself when the
            // queue had already drained at the old tail waiting
            // for this batch.
            player.appendToQueue(appended.map { $0.1 })
            recentKeys = Self.mergedRing(recentKeys,
                                         adding: appended.map { $0.0.key })
            Self.saveRecent(recentKeys, feedID: source.ringID, scope: scope)
            consecutiveFailures = 0
        } catch {
            guard stillOwned() else { return }
            consecutiveFailures += 1
            // Terminal failure is not silent: the tile unlights
            // and the listener is told the feed will end with
            // the queue and how to restart it. Returning without
            // stopping let the wrapper immediately start another
            // refill, hammering the feed with no backoff.
            guard consecutiveFailures < 5 else {
                stop()
                // A newer mode start already pending supersedes
                // this notice; its own outcome is what matters.
                if pendingModeID == nil {
                    ToastCenter.shared.show(source.stoppedToast)
                }
                return
            }
            if consecutiveFailures == 1, pendingModeID == nil,
               player.queueDrainedAwaitingAppend {
                ToastCenter.shared.show(source.retryToast)
            }
            // Back off inside the refill task so a failing
            // server is not hammered on every track change; the
            // wrapper re-checks the tail afterwards and retries
            // while songs remain. Shorter than the old flat 30s:
            // a drained tail sat silent through most of a song.
            let delay = [3.0, 6.0, 12.0, 24.0][consecutiveFailures - 1]
            try? await Task.sleep(for: .seconds(delay))
        }
    }
    #endif
}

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
