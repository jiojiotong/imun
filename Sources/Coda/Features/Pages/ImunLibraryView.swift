import SwiftUI

/// Server cap for playlist titles, counted in unicode scalars
/// like the server's length check. Every rename field enforces
/// it while typing instead of truncating silently on save.
func limitedPlaylistTitle(_ value: String) -> String {
    ImunServerAPI.cappedScalars(value, 512)
}

/// The library ("我的") page in the monochrome design: warm paper
/// background, ink type, hairline separators, colour only from
/// artwork. Account, liked songs, personal
/// playlists and collected shelves all live on the page.
@MainActor
struct ImunLibraryView: View {
    @ObservedObject private var api = ImunServerAPI.shared
    @ObservedObject private var store = ImunFavoritesStore.shared
    @State private var showLists = false
    @State private var showSettings = false
    @State private var personalLists: [ImunPersonalList] = []
    @State private var listsLoaded = false
    @State private var listsError: String?
    @State private var detailList: ImunPersonalList?
    @State private var showLiked = false
    @State private var renamingList: ImunPersonalList?
    @State private var renameTitle = ""
    @State private var renameBusy = false
    @State private var listsLoading = false
    /// Lists whose play load is in flight; a second tap used to
    /// start a second load and restart playback from the top.
    @State private var playingListIDs: Set<Int> = []
    @State private var listsGeneration = 0
    @State private var profileLoading = false
    /// In-flight refreshAll, keyed by account revision so a
    /// pull-to-refresh, the sync icon and a foreground return
    /// share one pass instead of tripling the requests -- while
    /// an account switch still starts its own pass.
    @State private var refreshInFlight: (revision: UUID, task: Task<Void, Never>)?
    /// Renames landed here that an in-flight list load may not
    /// contain yet; merging the load honors them instead of
    /// resurrecting the old title until the next refresh.
    @State private var pendingRenames: [Int: String] = [:]
    @Environment(\.openDestination) private var openDestination
    @Environment(\.scenePhase) private var scenePhase
    @Environment(\.colorScheme) private var colorScheme

    var body: some View {
        // Group favorites once per pass: items(kind) filtered the
        // whole list again for the wash, the liked card, every
        // shelf and the all-empty check (nine passes per render).
        let grouped = Dictionary(grouping: store.favorites, by: \.kind)
            .mapValues { $0.map(\.item) }
        return ScrollView {
            LazyVStack(alignment: .leading, spacing: 28) {
                // No header row: the gear floats over the account
                // row's top-trailing corner, so the account block
                // sits directly under the status bar instead of
                // below an empty 44pt strip plus stack spacing.
                ImunAccountPanel(isSyncing: store.isLoading || listsLoading || profileLoading) { Task { await refreshAll() } }
                    .overlay(alignment: .topTrailing) { settingsButton }
                if api.isLoggedIn {
                    likedSection(grouped["song"] ?? [])
                    personalListsSection
                    favoritesContent(grouped)
                }
                PlayerClearanceSpacer()
            }
            .padding(.top, 8)
        }
        .background {
            // The wash must run to the physical top edge: sized
            // to the scroll view it started below the status and
            // navigation bars, leaving a plain strip above a
            // hard horizontal seam where the tint began.
            ZStack(alignment: .top) {
                Theme.Mono.background(colorScheme)
                coverWash(grouped["song"]?.first)
            }
            .ignoresSafeArea()
        }
        .preference(key: AppPageBackgroundKey.self,
                    value: Theme.Mono.background(colorScheme))
        #if os(iOS) || os(tvOS)
        .navigationTitle("")
        #if !os(tvOS)
        .navigationBarTitleDisplayMode(.inline)
        #endif
        .hidePhoneNavigationBar()
        #else
        .appRootNavigationTitle(String(localized: "我的"))
        #endif
        #if !os(tvOS)
        .refreshable { await refreshAll() }
        #endif
        .task(id: api.tokenRevision) {
            // Never show the previous account's playlists, even
            // while the new account's list is still loading.
            personalLists = []; listsLoaded = false; listsError = nil
            pendingRenames = [:]
            // Sheets/alerts opened for the previous account must
            // not survive into the next one: the rename alert
            // would rename the old list id under the new token,
            // and the detail sheet kept showing its songs.
            detailList = nil; renamingList = nil; showLiked = false
            playingListIDs = []
            if api.isLoggedIn { await refreshAll() }
        }
        .onChange(of: scenePhase) { phase in
            if phase == .active && api.isLoggedIn { Task { await refreshAll() } }
        }
        .sheet(isPresented: $showSettings) {
            NavigationStack {
                SettingsView().navigationTitle("设置")
                    // The sheet is its own stack: without this the
                    // 开源许可 row in About is a dead tap here.
                    .navigationDestination(for: Destination.self) { destination in
                        if destination == .openSourceLicenses {
                            OpenSourceLicensesView()
                        }
                    }
                    .toolbar {
                        ToolbarItem(placement: .confirmationAction) {
                            Button("完成") { showSettings = false }
                        }
                    }
            }
            // Toasts raised inside the sheet (logout, account actions)
            // render on the root overlay, which the sheet covers.
            .modifier(ToastOverlay())
            // Destinations (e.g. 已下载 from storage) live behind the
            // sheet; close it first or the tap looks like a no-op.
            .environment(\.openDestination, { destination in
                showSettings = false
                openDestination(destination)
            })
        }
        .sheet(isPresented: $showLists, onDismiss: { Task { await loadPersonalLists() } }) {
            ImunPersonalLists(track: nil)
        }
        .sheet(item: $detailList) { list in
            ImunPersonalListDetail(list: list) { renamed in
                pendingRenames[renamed.id] = renamed.title
                if let index = personalLists.firstIndex(where: { $0.id == renamed.id }) {
                    personalLists[index] = renamed
                }
            }
        }
        .sheet(isPresented: $showLiked) {
            ImunLikedSongsDetail()
        }
        .alert("重命名歌单", isPresented: Binding(
            get: { renamingList != nil },
            set: { if !$0 { renamingList = nil } })) {
            TextField("歌单名称", text: $renameTitle)
                .onChange(of: renameTitle) { value in
                    if value.unicodeScalars.count > 512 {
                        renameTitle = limitedPlaylistTitle(value)
                    }
                }
            Button("保存") {
                if let list = renamingList { renameList(list, to: renameTitle) }
                renamingList = nil
            }
            .disabled(renameBusy || renameTitle.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
            Button("取消", role: .cancel) { renamingList = nil }
        }
    }

    private func renameList(_ list: ImunPersonalList, to rawTitle: String) {
        guard !renameBusy else { return }
        let name = limitedPlaylistTitle(
            rawTitle.trimmingCharacters(in: .whitespacesAndNewlines))
        guard !name.isEmpty else {
            ToastCenter.shared.show("歌单名称不能为空")
            return
        }
        guard name != list.title, api.isLoggedIn else { return }
        let revision = api.tokenRevision
        renameBusy = true
        Task { @MainActor in
            defer { renameBusy = false }
            do {
                let renamed = try await api.renameList(list.id, title: name)
                guard revision == api.tokenRevision else { return }
                pendingRenames[renamed.id] = renamed.title
                if let index = personalLists.firstIndex(where: { $0.id == list.id }) {
                    personalLists[index] = renamed
                }
                ToastCenter.shared.show("已重命名为「\(renamed.title)」")
            } catch is CancellationError {
                return
            } catch {
                guard revision == api.tokenRevision else { return }
                ToastCenter.shared.show(error.localizedDescription)
            }
        }
    }

    private func refreshAll() async {
        let revision = api.tokenRevision
        if let inFlight = refreshInFlight, inFlight.revision == revision {
            await inFlight.task.value
            return
        }
        let task = Task { @MainActor in
            profileLoading = true
            async let favorites: Void = store.refresh()
            async let lists: Void = loadPersonalLists()
            async let profile: Void = api.refreshProfile()
            _ = await (favorites, lists, profile)
            if revision == api.tokenRevision { profileLoading = false }
        }
        refreshInFlight = (revision, task)
        await task.value
        if refreshInFlight?.revision == revision { refreshInFlight = nil }
    }

    private func loadPersonalLists() async {
        let revision = api.tokenRevision
        guard api.isLoggedIn else {
            personalLists = []; listsLoaded = false; listsError = nil
            return
        }
        listsGeneration += 1
        let generation = listsGeneration
        listsLoading = true
        defer { if generation == listsGeneration { listsLoading = false } }
        do {
            let loaded = try await api.personalLists()
            guard revision == api.tokenRevision, generation == listsGeneration else { return }
            personalLists = loaded.map { list in
                guard let title = pendingRenames[list.id],
                      title != list.title else { return list }
                return ImunPersonalList(id: list.id, title: title)
            }
            pendingRenames = pendingRenames.filter { id, title in
                loaded.first(where: { $0.id == id })?.title != title
            }
            listsLoaded = true
            listsError = nil
        } catch is CancellationError {
            return
        } catch {
            guard revision == api.tokenRevision, generation == listsGeneration else { return }
            listsError = error.localizedDescription
        }
    }

    // MARK: - Header

    private var settingsButton: some View {
        Button { showSettings = true } label: {
            Image(systemName: "gearshape")
                .font(.title3).foregroundStyle(.primary)
                .frame(width: 44, height: 44)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .tvFocusLift()
        .accessibilityLabel("设置")
        .padding(.trailing, Theme.Layout.contentInset - 11)
        .offset(y: -8)
    }

    /// Faint blurred wash from the first liked cover behind the
    /// header and account row; artwork is the page's only colour.
    @ViewBuilder private func coverWash(_ first: ImunCatalogItem?) -> some View {
        if let cover = first?.coverURL, !cover.isEmpty {
            CachedAsyncImage(url: cover.resizedImageURL(256))
                // 300pt of wash below the content top, plus the
                // status/navigation strip it now extends through,
                // so the fade still ends where it did.
                .frame(height: 410)
                .frame(maxWidth: .infinity)
                .clipped()
                .blur(radius: 48)
                .opacity(colorScheme == .dark ? 0.22 : 0.16)
                .mask {
                    LinearGradient(colors: [.black, .clear],
                                   startPoint: .top, endPoint: .bottom)
                }
                .allowsHitTesting(false)
                .accessibilityHidden(true)
        }
    }

    // MARK: - Liked songs

    @ViewBuilder private func likedSection(_ songs: [ImunCatalogItem]) -> some View {
        VStack(alignment: .leading, spacing: 14) {
            sectionHeader("我喜欢的音乐") {
                if !songs.isEmpty {
                    Button { ImunSongQueue(songs).play() } label: {
                        Text("播放全部").frame(minHeight: 44).contentShape(Rectangle())
                    }
                    .font(.subheadline).foregroundStyle(.secondary)
                    .buttonStyle(.plain)
                    .tvFocusLift()
                }
            }
            if !songs.isEmpty {
                let queue = ImunSongQueue(songs)
                HStack(spacing: 16) {
                    Button { showLiked = true } label: {
                        HStack(spacing: 16) {
                            ImunCoverCollage(songs: songs)
                            VStack(alignment: .leading, spacing: 6) {
                                Text("喜欢的歌").font(.headline)
                                    .foregroundStyle(.primary)
                                Text("\(songs.count) 首")
                                    .font(.subheadline).foregroundStyle(.secondary)
                            }
                            Spacer(minLength: 0)
                            Image(systemName: "chevron.right")
                                .font(.subheadline.weight(.semibold))
                                .foregroundStyle(.tertiary)
                        }
                        .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .tvFocusLift()
                    .accessibilityLabel("查看喜欢的歌")
                    Button { queue.play() } label: {
                        Image(systemName: "play.fill")
                            .font(.system(size: 18))
                            .foregroundStyle(.primary)
                            .frame(width: 52, height: 52)
                            .overlay(Circle().strokeBorder(
                                Color.primary.opacity(0.85), lineWidth: 1.5))
                            .contentShape(Circle())
                    }
                    .buttonStyle(.plain)
                    .tvFocusLift()
                    .accessibilityLabel("播放喜欢的歌")
                }
                .padding(.horizontal, Theme.Layout.contentInset)
            } else if store.isLoading {
                ProgressView().frame(maxWidth: .infinity, minHeight: 72)
            } else if store.errorMessage == nil {
                // The section used to vanish entirely when empty,
                // so a new account never learned where likes land.
                #if os(tvOS)
                notice("还没有喜欢的歌。在歌曲的更多操作中选择添加到「我喜欢」试试。") { EmptyView() }
                #else
                notice("还没有喜欢的歌。点歌曲旁的爱心试试。") { EmptyView() }
                #endif
            }
        }
    }


    // MARK: - Personal playlists

    /// The user's own playlists on the page itself: tap a row for its songs, play button plays
    /// it, header button manages (create / rename / delete).
    @ViewBuilder private var personalListsSection: some View {
        VStack(alignment: .leading, spacing: 6) {
            sectionHeader("我的歌单") {
                Button { showLists = true } label: {
                    Text("管理").frame(minHeight: 44).contentShape(Rectangle())
                }
                .font(.subheadline).foregroundStyle(.secondary)
                .buttonStyle(.plain)
                .tvFocusLift()
            }
            if let listsError, personalLists.isEmpty {
                notice(listsError) {
                    Button { Task { await loadPersonalLists() } } label: {
                        Text("重试").frame(minHeight: 44).contentShape(Rectangle())
                    }
                    .font(.subheadline)
                }
            } else if let listsError {
                notice(listsError) {
                    Button { Task { await loadPersonalLists() } } label: {
                        Text("重试").frame(minHeight: 44).contentShape(Rectangle())
                    }
                    .font(.subheadline)
                }
                ForEach(personalLists) { list in
                    personalListRow(list)
                }
            } else if !listsLoaded && personalLists.isEmpty {
                ProgressView().frame(maxWidth: .infinity, minHeight: 72)
            } else if personalLists.isEmpty {
                #if os(tvOS)
                notice("还没有歌单。点「管理」创建，或在歌曲的更多操作中添加到歌单。") { EmptyView() }
                #else
                notice("还没有歌单。点「管理」创建，或长按歌曲添加到歌单。") { EmptyView() }
                #endif
            } else {
                ForEach(personalLists) { list in
                    personalListRow(list)
                }
            }
        }
    }

    private func personalListRow(_ list: ImunPersonalList) -> some View {
        HStack(spacing: 14) {
            Button { detailList = list } label: {
                HStack(spacing: 14) {
                    ZStack {
                        RoundedRectangle(cornerRadius: 10, style: .continuous)
                            .fill(Theme.Mono.placeholder(colorScheme).opacity(0.55))
                        Image(systemName: "music.note.list")
                            .font(.system(size: 22, weight: .light))
                            .foregroundStyle(.primary)
                    }
                    .frame(width: 56, height: 56)
                    Text(list.title).font(.body.weight(.medium))
                        .foregroundStyle(.primary).lineLimit(1)
                    Spacer(minLength: 0)
                }
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .tvFocusLift()
            Button {
                renameTitle = list.title
                renamingList = list
            } label: {
                Image(systemName: "pencil")
                    .font(.system(size: 15))
                    .foregroundStyle(.secondary)
                    .frame(width: 44, height: 44)
                    .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .tvFocusLift()
            .disabled(renameBusy)
            .accessibilityLabel("重命名歌单\(list.title)")
            Button { playPersonalList(list) } label: {
                Group {
                    if playingListIDs.contains(list.id) {
                        ProgressView().controlSize(.small)
                    } else {
                        Image(systemName: "play.fill")
                            .font(.system(size: 14))
                            .foregroundStyle(.primary)
                    }
                }
                .frame(width: 44, height: 44)
                .overlay(Circle().strokeBorder(
                    Theme.Mono.hairline(colorScheme), lineWidth: 1))
                .contentShape(Circle())
            }
            .buttonStyle(.plain)
            .tvFocusLift()
            // Guard in playPersonalList, never disable: the
            // spinner swap used to drop tvOS focus mid-load.
            .accessibilityLabel("播放歌单\(list.title)")
        }
        .padding(.horizontal, Theme.Layout.contentInset)
        .padding(.vertical, 7)
        #if !os(tvOS)
        .contextMenu {
            Button("重命名") {
                renameTitle = list.title
                renamingList = list
            }
            .disabled(renameBusy)
            Button("播放全部") { playPersonalList(list) }
                .disabled(playingListIDs.contains(list.id))
        }
        #endif
    }

    private func playPersonalList(_ list: ImunPersonalList) {
        guard !playingListIDs.contains(list.id) else { return }
        playingListIDs.insert(list.id)
        let revision = api.tokenRevision
        Task { @MainActor in
            defer { playingListIDs.remove(list.id) }
            do {
                let songs = try await api.personalSongs(list.id)
                guard revision == api.tokenRevision else { return }
                guard !songs.isEmpty else {
                    ToastCenter.shared.show("歌单还是空的")
                    return
                }
                ImunSongQueue(songs).play()
            } catch is CancellationError {
                return
            } catch {
                guard revision == api.tokenRevision else { return }
                ToastCenter.shared.show(error.localizedDescription)
            }
        }
    }

    // MARK: - Collected shelves

    @ViewBuilder private func favoritesContent(_ grouped: [String: [ImunCatalogItem]]) -> some View {
        if let error = store.errorMessage {
            notice(error) {
                UnauthorizedLoginButton(message: error)
                Button { Task { await store.refresh() } } label: {
                    Text("重试").frame(minHeight: 44).contentShape(Rectangle())
                }
                .font(.subheadline)
            }
        }
        shelf("收藏的歌单", values: grouped["playlist"] ?? [])
        shelf("收藏的电台", values: grouped["radio"] ?? [])
        shelf("收藏的专辑", values: grouped["album"] ?? [])
        shelf("收藏的歌手", values: grouped["artist"] ?? [])
        if !store.isLoading && store.errorMessage == nil
            && (grouped["playlist"] ?? []).isEmpty && (grouped["radio"] ?? []).isEmpty
            && (grouped["album"] ?? []).isEmpty && (grouped["artist"] ?? []).isEmpty {
            // Also covers "only liked songs": the shelves area
            // used to render as unexplained blank space.
            #if os(tvOS)
            notice("还没有收藏的歌单、专辑或歌手。在歌单、专辑或歌手页选择收藏试试。") { EmptyView() }
            #else
            notice("还没有收藏的歌单、专辑或歌手。点歌单旁的星标试试。") { EmptyView() }
            #endif
        }
    }

    private func sectionHeader<Action: View>(_ title: String,
                                             @ViewBuilder action: () -> Action) -> some View {
        HStack(alignment: .firstTextBaseline) {
            Text(title).font(Theme.Typography.sectionTitle)
            Spacer()
            action()
        }
        .padding(.horizontal, Theme.Layout.contentInset)
    }

    /// Inline notice: secondary text with a plain action beside it.
    private func notice<Footer: View>(_ message: String,
                                      @ViewBuilder footer: () -> Footer) -> some View {
        HStack(spacing: 12) {
            Text(message).font(.subheadline).foregroundStyle(.secondary)
            footer()
            Spacer(minLength: 0)
        }
        .padding(.horizontal, Theme.Layout.contentInset)
    }

    @ViewBuilder private func shelf(_ name: String, values: [ImunCatalogItem]) -> some View {
        if !values.isEmpty {
            VStack(alignment: .leading, spacing: 14) {
                Text(name)
                    .font(Theme.Typography.sectionTitle)
                    .padding(.horizontal, Theme.Layout.contentInset)
                ImunCardRow(items: values)
            }
        }
    }
}

@MainActor
struct ImunPersonalLists: View {
    let track: Track?
    @Environment(\.dismiss) private var dismiss
    @ObservedObject private var api = ImunServerAPI.shared
    @State private var lists: [ImunPersonalList] = []
    /// At least one successful load for the current account. Only
    /// gates the empty-state text: creating (and acting on a list
    /// already shown) must not wait on the list load, so a failed or
    /// slow load can no longer lock the sheet into retry-or-close.
    @State private var listsLoaded = false
    @State private var isLoadingLists = false
    @State private var loadFailed = false
    @State private var listTask: Task<Void, Never>?
    @State private var loadGeneration = 0
    @State private var listsRevision: UUID?
    /// Lists created in this sheet that a load snapshot may not
    /// contain yet, and lists deleted here that a snapshot taken
    /// before the delete may still contain. Merging a load result
    /// honors both instead of overwriting the mutation.
    @State private var pendingCreatedIDs: Set<Int> = []
    @State private var deletedListIDs: Set<Int> = []
    /// Same rename-vs-load merge as the library page.
    @State private var pendingRenames: [Int: String] = [:]
    @State private var title = ""
    @State private var busy = false
    @State private var message = ""
    @State private var renamingList: ImunPersonalList?
    @State private var renameTitle = ""
    /// Playlist deletion is server-side and irreversible; swipe and
    /// context menu used to delete on first tap with no confirm.
    @State private var pendingDelete: ImunPersonalList?
    @State private var detailList: ImunPersonalList?
    /// Idempotency key for the current create intent (title + song).
    /// A retry after a lost response reuses it, so the server
    /// returns the list it already made instead of a duplicate;
    /// a different title/song is a new intent with a fresh key.
    @State private var pendingCreateKey: String?
    @State private var pendingCreateSignature: String?
    @Environment(\.colorScheme) private var colorScheme

    private func createKey(title: String, song: ImunCatalogItem?) -> String {
        let signature = title + "\u{1}" + (song?.key ?? "")
        if pendingCreateSignature == signature, let pendingCreateKey {
            return pendingCreateKey
        }
        let key = UUID().uuidString
        pendingCreateSignature = signature
        pendingCreateKey = key
        return key
    }

    /// The server caps playlist titles at 512 characters
    /// (PlaylistCreate/PlaylistWithSongCreate); count unicode
    /// scalars like the server's length check, not graphemes.
    private static func limitedTitle(_ value: String) -> String {
        ImunServerAPI.cappedScalars(value, 512)
    }

    private var trimmedTitle: String {
        Self.limitedTitle(title.trimmingCharacters(in: .whitespacesAndNewlines))
    }

    /// Whether this track can actually be saved into a list. When it
    /// cannot, creating degrades to an empty list (with a warning)
    /// instead of refusing to create at all.
    private var trackCanBeSaved: Bool {
        guard let track else { return true }
        return PlatformMusicAPI.shared.imunItem(for: track.id) != nil
    }

    var body: some View {
        VStack {
            HStack {
                Text(track == nil ? "我的歌单" : "添加到歌单").font(.headline)
                Spacer()
                Button {
                    guard !isLoadingLists else { return }
                    loadLists()
                } label: {
                    Image(systemName: "arrow.clockwise")
                        .frame(width: 44, height: 44).contentShape(Rectangle())
                }
                .buttonStyle(.plain).tvFocusLift()
                .opacity(isLoadingLists ? 0.45 : 1)
                .accessibilityLabel("刷新歌单列表")
                Button("关闭") { dismiss() }
            }
            if let track {
                Text(track.name).lineLimit(1)
                if !trackCanBeSaved {
                    Text("当前歌曲来源无法识别，新建歌单将创建空歌单，这首歌不会加入。")
                        .font(.caption).foregroundStyle(.secondary)
                }
            }
            HStack {
                TextField("新歌单名称", text: $title)
                    .submitLabel(.done)
                    .onSubmit {
                        if !busy && api.isLoggedIn && !trimmedTitle.isEmpty { perform(nil) }
                    }
                    .onChange(of: title) { value in
                        if value.unicodeScalars.count > 512 { title = Self.limitedTitle(value) }
                    }
                Button(track == nil ? "创建" : (trackCanBeSaved ? "创建并添加" : "创建空歌单")) { perform(nil) }
                    // Guard in perform, never disable: disabling
                    // the focused create row mid-create dropped
                    // tvOS focus (and the field with it).
                    .opacity(busy || !api.isLoggedIn || trimmedTitle.isEmpty ? 0.45 : 1)
            }
            if busy || isLoadingLists { ProgressView() }
            if !message.isEmpty { Text(message).foregroundStyle(.secondary) }
            if loadFailed {
                Text("歌单列表加载失败，仍可新建歌单。")
                    .font(.caption).foregroundStyle(.secondary)
                Button("重试加载歌单") {
                    guard !isLoadingLists else { return }
                    loadLists()
                }
                .opacity(isLoadingLists ? 0.45 : 1)
            } else if listsLoaded && lists.isEmpty && !isLoadingLists {
                Text("还没有歌单，输入名称即可创建。")
                    .font(.caption).foregroundStyle(.secondary)
            }
            List {
                ForEach(lists) { list in
                    HStack(spacing: 8) {
                        Button {
                            // Browsing opens the songs (play / remove /
                            // reorder); adding keeps the one-tap add.
                            if track == nil { detailList = list } else { perform(list) }
                        } label: {
                            Label(list.title, systemImage: track == nil ? "music.note.list" : "plus")
                                .frame(maxWidth: .infinity, alignment: .leading)
                                .contentShape(Rectangle())
                        }
                        #if os(tvOS)
                        // Explicit focus stop for the actions that
                        // long-press/swipe reach on touch platforms.
                        Menu { listActions(list) } label: { TVMoreActionsLabel() }
                            .buttonStyle(.plain)
                            .tvFocusLift()
                            .accessibilityLabel("更多操作：\(list.title)")
                        #endif
                    }
                    #if !os(tvOS)
                    .contextMenu { listActions(list) }
                    #endif
                    .listRowBackground(Theme.Mono.surface(colorScheme))
                }
                #if !os(tvOS)
                .onDelete { offsets in
                    if let offset = offsets.first, lists.indices.contains(offset) {
                        pendingDelete = lists[offset]
                    }
                }
                #endif
            }
            #if !os(tvOS)
            .scrollContentBackground(.hidden)
            #endif
            // No .disabled(busy): row actions guard busy, and
            // disabling the list dropped tvOS focus mid-action.
        }.padding().frame(minWidth: 280, minHeight: 300)
        .tvContentWidth(1000)
        .monoPageBackground()
        // Presented as a sheet from the library and the player; toasts
        // raised here must render above the sheet, not on the root.
        .modifier(ToastOverlay())
        .sheet(item: $detailList) { list in
            ImunPersonalListDetail(list: list) { renamed in
                pendingRenames[renamed.id] = renamed.title
                if let index = lists.firstIndex(where: { $0.id == renamed.id }) {
                    lists[index] = renamed
                }
            }
        }
        .confirmationDialog(
            pendingDelete.map { "删除歌单「\($0.title)」？" } ?? "",
            isPresented: Binding(
                get: { pendingDelete != nil },
                set: { if !$0 { pendingDelete = nil } }),
            titleVisibility: .visible, presenting: pendingDelete) { list in
            Button("删除歌单", role: .destructive) { delete(list) }
            Button("取消", role: .cancel) {}
        } message: { _ in
            Text("歌单和其中的歌曲记录会从服务器删除，无法恢复。")
        }
        .alert("重命名歌单", isPresented: Binding(
            get: { renamingList != nil },
            set: { if !$0 { renamingList = nil } })) {
            TextField("歌单名称", text: $renameTitle)
                .onChange(of: renameTitle) { value in
                    if value.unicodeScalars.count > 512 {
                        renameTitle = limitedPlaylistTitle(value)
                    }
                }
            Button("保存") {
                if let list = renamingList { rename(list, to: renameTitle) }
                renamingList = nil
            }
            .disabled(renameTitle.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
            Button("取消", role: .cancel) { renamingList = nil }
        }
        .task(id: api.tokenRevision) {
            loadLists()
            await listTask?.value
        }
        .onDisappear { listTask?.cancel() }
    }

    @ViewBuilder
    private func listActions(_ list: ImunPersonalList) -> some View {
        if track == nil {
            Button("播放全部") { perform(list) }
        }
        Button("重命名") {
            renameTitle = list.title
            renamingList = list
        }
        Button("删除歌单", role: .destructive) { pendingDelete = list }
    }

    private func loadLists() {
        listTask?.cancel()
        loadGeneration += 1
        let generation = loadGeneration
        let revision = api.tokenRevision
        if listsRevision != revision {
            // A different account's lists must never show or be acted on.
            lists = []; listsLoaded = false
            pendingCreatedIDs = []; deletedListIDs = []
            pendingRenames = [:]
            // The typed title, the status line, the create
            // idempotency key and any open sub-sheet/dialog also
            // belong to the previous account: reusing the key
            // under a new account (or renaming/deleting the old
            // list id with the new token) must not happen.
            title = ""; message = ""
            pendingCreateKey = nil; pendingCreateSignature = nil
            detailList = nil; pendingDelete = nil; renamingList = nil
            listsRevision = revision
        }
        loadFailed = false
        guard api.isLoggedIn else {
            isLoadingLists = false
            message = "请先登录 imun 账号"
            return
        }
        isLoadingLists = true
        listTask = Task { @MainActor in
            defer { if generation == loadGeneration { isLoadingLists = false } }
            do {
                let loaded = try await api.personalLists()
                guard !Task.isCancelled, revision == api.tokenRevision else { return }
                let loadedIDs = Set(loaded.map(\.id))
                let visible = loaded
                    .filter { !deletedListIDs.contains($0.id) }
                    .map { list in
                        guard let title = pendingRenames[list.id],
                              title != list.title else { return list }
                        return ImunPersonalList(id: list.id, title: title)
                    }
                pendingRenames = pendingRenames.filter { id, title in
                    loaded.first(where: { $0.id == id })?.title != title
                }
                let localOnly = lists.filter {
                    pendingCreatedIDs.contains($0.id) && !loadedIDs.contains($0.id)
                }
                lists = localOnly + visible
                pendingCreatedIDs.subtract(loadedIDs)
                deletedListIDs.formIntersection(loadedIDs)
                listsLoaded = true
            } catch is CancellationError {
                return
            } catch {
                guard !Task.isCancelled, revision == api.tokenRevision else { return }
                // Keep whatever lists are already shown (including any
                // just created here); only the load is marked failed.
                message = error.localizedDescription
                loadFailed = true
            }
        }
    }

    /// Inline message plus toast: the sheet may dismiss right after,
    /// and a toast alone is easy to miss while it stays open.
    private func report(_ text: String) {
        message = text
        ToastCenter.shared.show(text)
    }

    private func upsert(_ list: ImunPersonalList) {
        lists.removeAll { $0.id == list.id }
        lists.insert(list, at: 0)
    }

    private func delete(_ list: ImunPersonalList) {
        guard !busy else { return }
        guard api.isLoggedIn else { report("请先登录 imun 账号"); return }
        let revision = api.tokenRevision
        busy = true
        message = ""
        Task { @MainActor in
            defer { busy = false }
            do {
                try await api.deleteList(list.id)
                guard revision == api.tokenRevision else { return }
                deletedListIDs.insert(list.id)
                pendingCreatedIDs.remove(list.id)
                lists.removeAll { $0.id == list.id }
                report("已删除歌单「\(list.title)」")
            } catch is CancellationError {
                return
            } catch {
                guard revision == api.tokenRevision else { return }
                report(error.localizedDescription)
            }
        }
    }

    private func rename(_ list: ImunPersonalList, to rawTitle: String) {
        // No busy guard here let a rename race a delete/add (and a
        // second rename) on the same list.
        guard !busy else { return }
        let name = Self.limitedTitle(
            rawTitle.trimmingCharacters(in: .whitespacesAndNewlines))
        guard !name.isEmpty else {
            report("歌单名称不能为空")
            return
        }
        guard name != list.title else { return }
        guard api.isLoggedIn else { report("请先登录 imun 账号"); return }
        let revision = api.tokenRevision
        busy = true
        Task { @MainActor in
            defer { busy = false }
            do {
                let renamed = try await api.renameList(list.id, title: name)
                guard revision == api.tokenRevision else { return }
                pendingRenames[renamed.id] = renamed.title
                if let index = lists.firstIndex(where: { $0.id == list.id }) {
                    lists[index] = renamed
                }
                report("已重命名为「\(renamed.title)」")
            } catch is CancellationError {
                return
            } catch {
                guard revision == api.tokenRevision else { return }
                report(error.localizedDescription)
            }
        }
    }

    private func perform(_ selected: ImunPersonalList?) {
        guard !busy else { return }
        guard api.isLoggedIn else { report("请先登录 imun 账号"); return }
        // Captured now: the create field is no longer disabled
        // while busy, so reading trimmedTitle inside the task
        // could pick up the next title being typed.
        let capturedTitle = trimmedTitle
        let revision = api.tokenRevision
        busy = true
        message = ""
        Task { @MainActor in
            defer { busy = false }
            do {
                if let track {
                    let song = PlatformMusicAPI.shared.imunItem(for: track.id)
                    if let selected {
                        guard let song else {
                            report("当前歌曲来源无法识别，无法加入已有歌单；新建歌单将创建空歌单")
                            return
                        }
                        // No membership check: re-adding a song the
                        // list already held duplicated it. If the
                        // check itself fails, do not add blind.
                        let existing = try await api.personalSongs(selected.id)
                        guard revision == api.tokenRevision else { return }
                        // Compare normalized ids: a stored "123"
                        // already holds this song when it arrives
                        // as the "0123" variant (server merges).
                        if existing.contains(where: {
                            $0.provider == song.provider
                                && ImunServerAPI.normalizedRemoteID(
                                    provider: $0.provider, id: $0.id)
                                    == ImunServerAPI.normalizedRemoteID(
                                        provider: song.provider, id: song.id)
                        }) {
                            report("「\(selected.title)」已包含这首歌")
                            dismiss()
                            return
                        }
                        try await api.addSong(song, to: selected.id)
                        guard revision == api.tokenRevision else { return }
                        upsert(selected)
                        report("已添加到「\(selected.title)」")
                        dismiss()
                    } else {
                        let name = capturedTitle
                        guard !name.isEmpty else { report("请输入歌单名称"); return }
                        let list: ImunPersonalList
                        let feedback: String
                        if let song {
                            list = try await api.createList(name, with: song,
                                idempotencyKey: createKey(title: name, song: song))
                            feedback = "已创建歌单「\(list.title)」并添加歌曲"
                        } else {
                            // Degrade to an empty list rather than
                            // refusing the create the user asked for.
                            list = try await api.createList(name,
                                idempotencyKey: createKey(title: name, song: nil))
                            feedback = "已创建空歌单「\(list.title)」，当前歌曲来源无法识别，未能加入"
                        }
                        guard revision == api.tokenRevision else { return }
                        title = ""
                        pendingCreateKey = nil
                        pendingCreateSignature = nil
                        pendingCreatedIDs.insert(list.id)
                        upsert(list)
                        report(feedback)
                        dismiss()
                    }
                } else if let selected {
                    let songs = try await api.personalSongs(selected.id)
                    guard revision == api.tokenRevision else { return }
                    guard !songs.isEmpty else { report("歌单还是空的"); return }
                    if ImunSongQueue(songs).play() { dismiss() }
                } else {
                    let name = capturedTitle
                    guard !name.isEmpty else { report("请输入歌单名称"); return }
                    let list = try await api.createList(name,
                                idempotencyKey: createKey(title: name, song: nil))
                    guard revision == api.tokenRevision else { return }
                    title = ""
                    pendingCreateKey = nil
                    pendingCreateSignature = nil
                    pendingCreatedIDs.insert(list.id)
                    upsert(list)
                    report("已创建歌单「\(list.title)」")
                }
            } catch is CancellationError {
                return
            } catch {
                guard revision == api.tokenRevision else { return }
                report(error.localizedDescription)
            }
        }
    }
}

/// One personal playlist's songs: play, remove, and drag to
/// reorder. Until now tapping a list only played it -- the
/// server's delete-song endpoint had no client entry at all, and
/// there was no way to see or fix a list's contents.
@MainActor
/// 2x2 cover collage shared by the liked card and playlist
/// detail; missing covers are quiet gray discs.
struct ImunCoverCollage: View {
    let covers: [String]
    var side: CGFloat = 92
    @Environment(\.colorScheme) private var colorScheme

    init(covers: [String], side: CGFloat = 92) {
        self.covers = covers
        self.side = side
    }

    /// Distinct covers straight from the songs, stopping at four:
    /// mapping every liked song's coverURL per render (and then
    /// showing the same album cover four times when the first
    /// songs share an album) was the old behaviour.
    init(songs: [ImunCatalogItem], side: CGFloat = 92) {
        var distinct: [String] = []
        var nonEmpty = 0
        for song in songs {
            if distinct.count == 4 { break }
            guard !song.coverURL.isEmpty else { continue }
            nonEmpty += 1
            if !distinct.contains(song.coverURL) { distinct.append(song.coverURL) }
        }
        // Fewer than four distinct covers among four or more
        // songs: cycle what there is so the tile stays filled
        // (ABAB) instead of three gray discs beside one cover.
        if distinct.count < 4, nonEmpty >= 4, !distinct.isEmpty {
            let base = distinct
            while distinct.count < 4 { distinct.append(base[distinct.count % base.count]) }
        }
        self.covers = distinct
        self.side = side
    }

    var body: some View {
        let cells = Array(covers.prefix(4))
        let cell = (side - 2) / 2
        VStack(spacing: 2) {
            HStack(spacing: 2) { collageCell(cells, 0, cell); collageCell(cells, 1, cell) }
            HStack(spacing: 2) { collageCell(cells, 2, cell); collageCell(cells, 3, cell) }
        }
        .frame(width: side, height: side)
        .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
        .accessibilityHidden(true)
    }

    @ViewBuilder private func collageCell(_ covers: [String], _ index: Int,
                                          _ cell: CGFloat) -> some View {
        if covers.indices.contains(index), !covers[index].isEmpty {
            CachedAsyncImage(url: covers[index].resizedImageURL(128))
                .frame(width: cell, height: cell).clipped()
        } else {
            ZStack {
                Theme.Mono.placeholder(colorScheme)
                Circle().strokeBorder(Color.primary.opacity(0.35), lineWidth: 1)
                    .frame(width: 16, height: 16)
                Circle().fill(Color.primary.opacity(0.35))
                    .frame(width: 3, height: 3)
            }
            .frame(width: cell, height: cell)
        }
    }
}

struct ImunPersonalListDetail: View {
    let list: ImunPersonalList
    var onRenamed: ((ImunPersonalList) -> Void)? = nil
    @State private var title: String
    @State private var showRename = false
    @State private var renameTitle = ""
    @State private var renameBusy = false

    init(list: ImunPersonalList,
         onRenamed: ((ImunPersonalList) -> Void)? = nil) {
        self.list = list
        self.onRenamed = onRenamed
        _title = State(initialValue: list.title)
    }
    @Environment(\.dismiss) private var dismiss
    @Environment(\.colorScheme) private var colorScheme
    @ObservedObject private var api = ImunServerAPI.shared
    @State private var songs: [ImunCatalogItem] = []
    @State private var loaded = false
    @State private var loading = false
    @State private var message = ""
    @State private var editing = false
    /// Serializes reorder saves: rapid drags queue behind the
    /// in-flight PUT instead of racing it, so the server always
    /// ends with the last order the user made.
    @State private var reorderTask: Task<Void, Never>?
    @State private var reorderGeneration = 0
    /// Songs deleted here, keyed to the load generation at which
    /// the delete completed (Int.max while it is in flight). A
    /// reorder PUT or a refresh snapshot from before the delete
    /// must not resurrect them, so both filter these keys out;
    /// a failed delete unmarks and reloads. The tombstone used
    /// to live forever, so a song re-added on another device
    /// stayed invisible in this view until it was recreated: a
    /// load that STARTED after the delete completed trusts the
    /// server snapshot and clears the tombstone.
    @State private var deletedGenerations: [String: Int] = [:]
    /// Load generation: the refresh button and the initial task can
    /// overlap, and the older response must not overwrite the newer.
    @State private var loadGeneration = 0
    @StateObject private var playing = ImunPlayingState()

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            topBar
            header
            actionRow
            Rectangle()
                .fill(Theme.Mono.hairline(colorScheme))
                .frame(height: 1)
                .padding(.horizontal, Theme.Layout.contentInset)
                .padding(.top, 20)
            content
        }
        .frame(minWidth: 300, minHeight: 360)
        .tvContentWidth(1100)
        .monoPageBackground()
        .modifier(ToastOverlay())
        .alert("重命名歌单", isPresented: $showRename) {
            TextField("歌单名称", text: $renameTitle)
                .onChange(of: renameTitle) { value in
                    if value.unicodeScalars.count > 512 {
                        renameTitle = limitedPlaylistTitle(value)
                    }
                }
            Button("保存") { rename(to: renameTitle) }
                .disabled(renameBusy || renameTitle.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
            Button("取消", role: .cancel) {}
        }
        .task { await load() }
        .onChange(of: api.tokenRevision) { _ in
            // Logout / account switch while the sheet is up: the
            // songs on screen belong to the previous account.
            songs = []
            dismiss()
        }
    }

    private var topBar: some View {
        HStack(spacing: 16) {
            Spacer()
            #if !os(tvOS)
            Button(editing ? "完成" : "编辑") { editing.toggle() }
                .font(.subheadline).foregroundStyle(.secondary)
                .buttonStyle(.plain)
                .tvFocusLift()
                // Deleting the last song while editing used to
                // disable 完成 and trap the sheet in edit mode.
                .disabled(songs.isEmpty && !editing)
            #endif
            Button { dismiss() } label: {
                Image(systemName: "xmark")
                    .font(.system(size: 13, weight: .semibold))
                    .foregroundStyle(.secondary)
                    .frame(width: 44, height: 44)
                    .background {
                        Circle().fill(Theme.Mono.fill(colorScheme))
                            .frame(width: 32, height: 32)
                    }
                    .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .tvFocusLift()
            .accessibilityLabel("关闭")
        }
        .padding(.horizontal, Theme.Layout.contentInset)
        .padding(.top, 14)
    }

    private var header: some View {
        HStack(spacing: 16) {
            ImunCoverCollage(songs: songs, side: 96)
            VStack(alignment: .leading, spacing: 6) {
                Button {
                    renameTitle = title
                    showRename = true
                } label: {
                    HStack(spacing: 6) {
                        Text(title).font(Theme.Typography.detailTitle)
                            .lineLimit(2).multilineTextAlignment(.leading)
                            .foregroundStyle(.primary)
                        Image(systemName: "pencil")
                            .font(.subheadline).foregroundStyle(.secondary)
                    }
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .tvFocusLift()
                .disabled(renameBusy)
                .accessibilityLabel("重命名歌单")
                if loaded {
                    Text("\(songs.count) 首")
                        .font(.subheadline).foregroundStyle(.secondary)
                }
            }
            Spacer(minLength: 0)
        }
        .padding(.horizontal, Theme.Layout.contentInset)
        .padding(.top, 18)
    }

    private var actionRow: some View {
        MonoPlaylistActions(
            playEnabled: !songs.isEmpty,
            onPlay: { if ImunSongQueue(songs).play() { dismiss() } },
            onShuffle: {
                if ImunSongQueue(songs.shuffled()).play() { dismiss() }
            },
            refreshLabel: "刷新",
            isRefreshing: loading,
            onRefresh: { Task { await load() } }
        )
        .padding(.horizontal, Theme.Layout.contentInset)
        .padding(.top, 20)
    }

    @ViewBuilder private var content: some View {
        if !message.isEmpty {
            HStack(spacing: 12) {
                Text(message).font(.subheadline).foregroundStyle(.secondary)
                Button { Task { await load() } } label: {
                    Text("重试").frame(minHeight: 44).contentShape(Rectangle())
                }
                .font(.subheadline)
                Spacer(minLength: 0)
            }
            .padding(.horizontal, Theme.Layout.contentInset)
            .padding(.top, 16)
        }
        if loaded && songs.isEmpty && !loading {
            VStack(spacing: 10) {
                Image(systemName: "music.note.list")
                    .font(.system(size: 34, weight: .light))
                    .foregroundStyle(.tertiary)
                Text("歌单还是空的")
                    .font(.headline).foregroundStyle(.primary)
                Group {
                    #if os(tvOS)
                    Text("在歌曲的更多操作中选择「添加到歌单」即可加入。")
                    #else
                    Text("长按歌曲选择「添加到歌单」即可加入。")
                    #endif
                }
                .font(.subheadline).foregroundStyle(.secondary)
                .multilineTextAlignment(.center)
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
            .padding(.horizontal, Theme.Layout.contentInset)
        } else if songs.isEmpty && message.isEmpty {
            ProgressView()
                .frame(maxWidth: .infinity, maxHeight: .infinity)
        } else if songs.isEmpty {
            // Load failed with nothing to show: the message and
            // retry above are the state, not an endless spinner.
            VStack(spacing: 10) {
                Image(systemName: "wifi.exclamationmark")
                    .font(.system(size: 34, weight: .light))
                    .foregroundStyle(.tertiary)
                Text("歌单加载失败")
                    .font(.headline).foregroundStyle(.primary)
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
            .padding(.horizontal, Theme.Layout.contentInset)
        } else {
            List {
                ForEach(songs, id: \.key) { song in
                    songRow(song)
                        .listRowInsets(EdgeInsets(
                            top: 7, leading: Theme.Layout.contentInset,
                            bottom: 7, trailing: Theme.Layout.contentInset))
                        .listRowBackground(Color.clear)
                        #if !os(tvOS)
                        .listRowSeparatorTint(Theme.Mono.hairline(colorScheme))
                        #endif
                }
                #if !os(tvOS)
                // Swipe-delete and drag-reorder are touch gestures;
                // tvOS removes via the row's more-actions Menu.
                .onDelete { offsets in deleteSongs(at: offsets) }
                .onMove { offsets, destination in
                    songs.move(fromOffsets: offsets, toOffset: destination)
                    saveOrder()
                }
                #endif
            }
            .listStyle(.plain)
            #if !os(tvOS)
            .scrollContentBackground(.hidden)
            #endif
            #if !os(tvOS)
            .environment(\.editMode, .constant(editing ? .active : .inactive))
            #endif
        }
    }

    private func songRow(_ song: ImunCatalogItem) -> some View {
        HStack(spacing: 8) {
        Button { ImunSongQueue(songs).play(song) } label: {
            HStack(spacing: 10) {
                CachedAsyncImage(url: song.coverURL.resizedImageURL(128))
                    #if os(tvOS)
                    .frame(width: 60, height: 60)
                    #else
                    .frame(width: 46, height: 46)
                    #endif
                    .clipShape(RoundedRectangle(cornerRadius: 7, style: .continuous))
                VStack(alignment: .leading, spacing: 5) {
                    Text(song.title).font(.body.weight(.medium))
                        .foregroundStyle(.primary).lineLimit(1)
                    HStack(spacing: 6) {
                        Text(song.platformName).font(.caption2.weight(.medium))
                            .foregroundStyle(.secondary).fixedSize()
                        Text(song.subtitle).font(.caption)
                            .foregroundStyle(.secondary).lineLimit(1)
                    }
                }
                Spacer(minLength: 0)
                if isCurrent(song) {
                    Image(systemName: playing.isPlaying
                          ? "speaker.wave.2.fill" : "pause.fill")
                        .font(.caption).foregroundStyle(.primary)
                        .accessibilityHidden(true)
                }
                if let duration = song.durationMS, duration > 0 {
                    Text(imunDurationText(duration))
                        .font(.caption.monospacedDigit())
                        .foregroundStyle(.secondary)
                }
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .tvFocusLift()
        .accessibilityLabel(isCurrent(song)
            ? "正在播放：\(song.title)，\(song.subtitle)"
            : "\(song.title)，\(song.subtitle)")
        .frame(maxWidth: .infinity, alignment: .leading)
        #if os(tvOS)
        Menu {
            Button("播放") { ImunSongQueue(songs).play(song) }
            Button("从歌单移除", role: .destructive) {
                if let index = songs.firstIndex(where: { $0.key == song.key }) {
                    deleteSongs(at: IndexSet(integer: index))
                }
            }
        } label: { TVMoreActionsLabel() }
            .buttonStyle(.plain)
            .tvFocusLift()
            .accessibilityLabel("更多操作：\(song.title)")
        #endif
        }
        #if !os(tvOS)
        .contextMenu {
            Button("播放") { ImunSongQueue(songs).play(song) }
            Button("从歌单移除", role: .destructive) {
                if let index = songs.firstIndex(where: { $0.key == song.key }) {
                    deleteSongs(at: IndexSet(integer: index))
                }
            }
        }
        #endif
    }

    private func isCurrent(_ song: ImunCatalogItem) -> Bool {
        guard let track = song.track() else { return false }
        return playing.trackID == track.id
    }

    private func rename(to rawTitle: String) {
        guard !renameBusy else { return }
        let name = limitedPlaylistTitle(
            rawTitle.trimmingCharacters(in: .whitespacesAndNewlines))
        guard !name.isEmpty else {
            ToastCenter.shared.show("歌单名称不能为空")
            return
        }
        guard name != title, api.isLoggedIn else { return }
        let revision = api.tokenRevision
        renameBusy = true
        Task { @MainActor in
            defer { renameBusy = false }
            do {
                let renamed = try await api.renameList(list.id, title: name)
                guard revision == api.tokenRevision else { return }
                title = renamed.title
                onRenamed?(renamed)
                ToastCenter.shared.show("已重命名为「\(renamed.title)」")
            } catch is CancellationError {
                return
            } catch {
                guard revision == api.tokenRevision else { return }
                ToastCenter.shared.show(error.localizedDescription)
            }
        }
    }

    private func load() async {
        let revision = api.tokenRevision
        loadGeneration += 1
        let generation = loadGeneration
        loading = true
        defer { if generation == loadGeneration { loading = false } }
        do {
            let rows = try await api.personalSongs(list.id)
            guard revision == api.tokenRevision,
                  generation == loadGeneration else { return }
            songs = rows.filter {
                (deletedGenerations[$0.key] ?? -1) < generation
            }
            for key in Array(deletedGenerations.keys)
            where (deletedGenerations[key] ?? -1) < generation {
                deletedGenerations[key] = nil
            }
            loaded = true
            message = ""
            // Preheat the head so play-all / an early tap is a
            // server cache hit, like the catalog playlist page.
            let tracks = ImunSongQueue(songs).tracks
            if !tracks.isEmpty {
                PlayerService.shared.warmPlaylistHead(tracks)
            }
        } catch is CancellationError {
            return
        } catch {
            guard revision == api.tokenRevision,
                  generation == loadGeneration else { return }
            message = error.localizedDescription
        }
    }

    private func deleteSongs(at offsets: IndexSet) {
        let removed = offsets.map { songs[$0] }
        songs.remove(atOffsets: offsets)
        if songs.isEmpty { editing = false }
        for song in removed { deletedGenerations[song.key] = Int.max }
        let revision = api.tokenRevision
        Task { @MainActor in
            var deleted: [ImunCatalogItem] = []
            do {
                for song in removed {
                    try await api.deleteSong(song, from: list.id)
                    deleted.append(song)
                }
                guard revision == api.tokenRevision else { return }
                for song in deleted {
                    deletedGenerations[song.key] = loadGeneration
                }
                ToastCenter.shared.show("已从歌单移除")
            } catch is CancellationError {
                return
            } catch {
                guard revision == api.tokenRevision else { return }
                // Partial failure: the songs already deleted stay
                // tombstoned; only the failed and unattempted
                // ones unmark so the reload shows what is still
                // there. Unmarking all resurrected deleted songs
                // until the reload landed (and forever if the
                // reload snapshot predated the deletes).
                for song in deleted {
                    deletedGenerations[song.key] = loadGeneration
                }
                for song in removed where !deleted.contains(where: { $0.key == song.key }) {
                    deletedGenerations[song.key] = nil
                }
                message = deleted.isEmpty
                    ? error.localizedDescription
                    : "已移除 \(deleted.count) 首，其余移除失败：\(error.localizedDescription)"
                await load()
            }
        }
    }

    private func saveOrder() {
        let ordered = songs
        let revision = api.tokenRevision
        reorderGeneration += 1
        let generation = reorderGeneration
        let previous = reorderTask
        reorderTask = Task { @MainActor in
            // Wait for the earlier save to land before sending this
            // one; concurrent PUTs could arrive out of order and
            // resurrect an older arrangement.
            await previous?.value
            do {
                // Filter at send time, not capture time: a song
                // deleted while this save queued behind an earlier
                // one would otherwise be written back by the PUT.
                try await api.reorderSongs(
                    ordered.filter { deletedGenerations[$0.key] == nil },
                    in: list.id)
            } catch is CancellationError {
                return
            } catch {
                guard revision == api.tokenRevision else { return }
                // Only the newest save reports/reloads: a queued
                // newer order is already on its way and reloading
                // now would clobber the rows being dragged.
                guard generation == reorderGeneration else { return }
                message = error.localizedDescription
                await load()
            }
        }
    }
}


/// Liked songs behind the collage card: the page itself only
/// shows the card, tapping it lists the songs here.
@MainActor
struct ImunLikedSongsDetail: View {
    @Environment(\.dismiss) private var dismiss
    @ObservedObject private var store = ImunFavoritesStore.shared

    private var songs: [ImunCatalogItem] {
        store.favorites.filter { $0.kind == "song" }.map(\.item)
    }

    var body: some View {
        let queue = ImunSongQueue(songs)
        VStack(alignment: .leading, spacing: 0) {
            HStack {
                VStack(alignment: .leading, spacing: 4) {
                    Text("我喜欢的音乐").font(.headline)
                    Text("\(songs.count) 首")
                        .font(.subheadline).foregroundStyle(.secondary)
                }
                Spacer()
                Button("关闭") { dismiss() }
            }
            .padding(.horizontal, Theme.Layout.contentInset)
            .padding(.top, 16)
            HStack(spacing: 20) {
                Button {
                    if queue.play() { dismiss() }
                } label: {
                    Label("播放全部", systemImage: "play.fill")
                        .frame(minHeight: 44).contentShape(Rectangle())
                }
                .disabled(songs.isEmpty)
                Button {
                    if ImunSongQueue(songs.shuffled()).play() { dismiss() }
                } label: {
                    Label("随机播放", systemImage: "shuffle")
                        .frame(minHeight: 44).contentShape(Rectangle())
                }
                .disabled(songs.isEmpty)
                Spacer()
            }
            .font(.subheadline)
            .padding(.horizontal, Theme.Layout.contentInset)
            .padding(.vertical, 12)
            if songs.isEmpty {
                #if os(tvOS)
                Text("还没有喜欢的歌。在歌曲的更多操作中选择添加到「我喜欢」试试。")
                    .font(.subheadline).foregroundStyle(.secondary)
                    .padding(.horizontal, Theme.Layout.contentInset)
                #else
                Text("还没有喜欢的歌。点歌曲旁的爱心试试。")
                    .font(.subheadline).foregroundStyle(.secondary)
                    .padding(.horizontal, Theme.Layout.contentInset)
                #endif
                Spacer()
            } else {
                ScrollView {
                    LazyVStack(spacing: 0) {
                        ImunSongRows(queue: queue)
                    }
                    .padding(.bottom, 16)
                }
            }
        }
        .frame(minWidth: 300, minHeight: 360)
        .tvContentWidth(1100)
        .monoPageBackground()
        .modifier(ToastOverlay())
        .task {
            if !queue.tracks.isEmpty {
                PlayerService.shared.warmPlaylistHead(queue.tracks)
            }
        }
    }
}

#if os(iOS) || os(tvOS)
extension View {
    /// The library page carries its own header (gear + account
    /// row), so on phone the empty inline navigation bar was a
    /// blank strip above it. Pushed destinations apply their
    /// own bar visibility and keep their back button; iPad
    /// chrome is untouched.
    @ViewBuilder func hidePhoneNavigationBar() -> some View {
        if UIDevice.current.userInterfaceIdiom == .phone {
            #if !os(tvOS)
            toolbar(.hidden, for: .navigationBar)
            #endif
        } else {
            self
        }
    }
}
#endif
