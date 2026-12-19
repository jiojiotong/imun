import SwiftUI

@MainActor
struct ImunLibraryView: View {
    @ObservedObject private var api = ImunServerAPI.shared
    @ObservedObject private var store = ImunFavoritesStore.shared
    @State private var showLists = false
    @State private var showSettings = false
    @Environment(\.openLogin) private var openLogin
    @Environment(\.scenePhase) private var scenePhase

    var body: some View {
        ScrollView {
            LazyVStack(alignment: .leading, spacing: Theme.Spacing.section) {
                HStack(spacing: 14) {
                    Image(systemName: "person.crop.circle.fill")
                        .resizable().scaledToFit().frame(width: 56, height: 56)
                        .foregroundStyle(Theme.accent)
                    if let email = api.email {
                        VStack(alignment: .leading, spacing: 4) {
                            Text(email).font(.headline).lineLimit(1).truncationMode(.middle)
                            Text("imun · \(store.favorites.count) 项收藏").font(.subheadline).foregroundStyle(.secondary)
                        }
                    } else {
                        Button("登录或注册 imun") { openLogin() }.buttonStyle(.borderedProminent)
                    }
                    Spacer(minLength: 0)
                    Button { showSettings = true } label: {
                        Image(systemName: "gearshape").font(.title2).frame(width: 44, height: 44)
                    }.buttonStyle(.plain).accessibilityLabel("设置")
                }.padding(.horizontal, Theme.Layout.contentInset)
                HStack(spacing: 16) {
                    NavigationLink(value: Destination.downloaded) {
                        Label("已下载", systemImage: "arrow.down.circle")
                    }
                    Spacer()
                    if api.isLoggedIn {
                        Button("我的歌单") { showLists = true }
                            .sheet(isPresented: $showLists) { ImunPersonalLists(track: nil) }
                        Button { Task { await store.refresh() } } label: {
                            Label("同步收藏", systemImage: "arrow.clockwise")
                        }.disabled(store.isLoading)
                    }
                }.font(.subheadline).padding(.horizontal, Theme.Layout.contentInset)
                if !api.isLoggedIn {
                    Text("登录后可以在多台设备上查看和管理收藏。")
                        .font(.subheadline).foregroundStyle(.secondary).padding(.horizontal, Theme.Layout.contentInset)
                } else {
                    if store.isLoading { ProgressView().frame(maxWidth: .infinity) }
                    if let error = store.errorMessage {
                        Text(error).foregroundStyle(.secondary).padding(.horizontal, Theme.Layout.contentInset)
                    } else if store.favorites.isEmpty && !store.isLoading {
                        Text("还没有收藏。点歌单旁的星标或歌曲旁的爱心试试。")
                            .foregroundStyle(.secondary).padding(.horizontal, Theme.Layout.contentInset)
                    }
                    shelf("收藏的歌单", kind: "playlist")
                    shelf("收藏的电台", kind: "radio")
                    shelf("收藏的专辑", kind: "album")
                    shelf("收藏的歌手", kind: "artist")
                    let songs = items("song")
                    if !songs.isEmpty {
                        let queue = ImunSongQueue(songs)
                        HStack {
                            Text("我喜欢的音乐").font(Theme.Typography.sectionTitle)
                            Spacer()
                            Button { queue.play() } label: { Label("播放全部", systemImage: "play.fill") }
                                .font(.caption.weight(.medium))
                        }.padding(.horizontal, Theme.Layout.contentInset)
                        ImunSongRows(queue: queue)
                    }
                }
                PlayerClearanceSpacer()
            }
            .padding(.top, 12)
        }
        .appRootNavigationTitle(String(localized: "我的"))
        .refreshable { await store.refresh() }
        .task(id: api.tokenRevision) { if api.isLoggedIn { await store.refresh() } }
        .onChange(of: scenePhase) { phase in
            if phase == .active && api.isLoggedIn { Task { await store.refresh() } }
        }
        .sheet(isPresented: $showSettings) {
            NavigationStack {
                SettingsView().navigationTitle("设置")
                    .toolbar {
                        ToolbarItem(placement: .confirmationAction) {
                            Button("完成") { showSettings = false }
                        }
                    }
            }
            // Toasts raised inside the sheet (logout, account actions)
            // render on the root overlay, which the sheet covers.
            .modifier(ToastOverlay())
        }
    }

    private func items(_ kind: String) -> [ImunCatalogItem] {
        store.favorites.filter { $0.kind == kind }.map(\.item)
    }

    @ViewBuilder private func shelf(_ name: String, kind: String) -> some View {
        let values = items(kind)
        if !values.isEmpty {
            VStack(alignment: .leading, spacing: 12) {
                Text(name).font(Theme.Typography.sectionTitle).padding(.horizontal, Theme.Layout.contentInset)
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
        String(String.UnicodeScalarView(Array(value.unicodeScalars.prefix(512))))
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
                Button { loadLists() } label: {
                    Image(systemName: "arrow.clockwise").frame(width: 36, height: 36)
                }
                .buttonStyle(.plain).disabled(isLoadingLists)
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
                    .onChange(of: title) { value in
                        if value.unicodeScalars.count > 512 { title = Self.limitedTitle(value) }
                    }
                Button(track == nil ? "创建" : (trackCanBeSaved ? "创建并添加" : "创建空歌单")) { perform(nil) }
                    .disabled(busy || !api.isLoggedIn || trimmedTitle.isEmpty)
            }.disabled(busy)
            if busy || isLoadingLists { ProgressView() }
            if !message.isEmpty { Text(message).foregroundStyle(.secondary) }
            if loadFailed {
                Text("歌单列表加载失败，仍可新建歌单。")
                    .font(.caption).foregroundStyle(.secondary)
                Button("重试加载歌单") { loadLists() }.disabled(isLoadingLists)
            } else if listsLoaded && lists.isEmpty && !isLoadingLists {
                Text("还没有歌单，输入名称即可创建。")
                    .font(.caption).foregroundStyle(.secondary)
            }
            List {
                ForEach(lists) { list in
                    Button {
                        // Browsing opens the songs (play / remove /
                        // reorder); adding keeps the one-tap add.
                        if track == nil { detailList = list } else { perform(list) }
                    } label: {
                        Label(list.title, systemImage: track == nil ? "music.note.list" : "plus")
                    }
                    .contextMenu {
                        if track == nil {
                            Button("播放全部") { perform(list) }
                        }
                        Button("重命名") {
                            renameTitle = list.title
                            renamingList = list
                        }
                        Button("删除歌单", role: .destructive) { pendingDelete = list }
                    }
                }
                .onDelete { offsets in
                    if let offset = offsets.first, lists.indices.contains(offset) {
                        pendingDelete = lists[offset]
                    }
                }
            }.disabled(busy)
        }.padding().frame(minWidth: 280, minHeight: 300)
        // Presented as a sheet from the library and the player; toasts
        // raised here must render above the sheet, not on the root.
        .modifier(ToastOverlay())
        .sheet(item: $detailList) { list in
            ImunPersonalListDetail(list: list)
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
            Button("保存") {
                if let list = renamingList { rename(list, to: renameTitle) }
                renamingList = nil
            }
            Button("取消", role: .cancel) { renamingList = nil }
        }
        .task(id: api.tokenRevision) {
            loadLists()
            await listTask?.value
        }
        .onDisappear { listTask?.cancel() }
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
                let visible = loaded.filter { !deletedListIDs.contains($0.id) }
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
                        if existing.contains(where: { $0.provider == song.provider && $0.id == song.id }) {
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
                        let name = trimmedTitle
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
                    ImunSongQueue(songs).play()
                    dismiss()
                } else {
                    let name = trimmedTitle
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
struct ImunPersonalListDetail: View {
    let list: ImunPersonalList
    @Environment(\.dismiss) private var dismiss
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
    /// Songs deleted here whose DELETE may not have landed yet.
    /// A reorder PUT or a refresh snapshot from before the delete
    /// must not resurrect them, so both filter these keys out;
    /// a failed delete unmarks and reloads.
    @State private var deletedKeys: Set<String> = []
    /// Load generation: the refresh button and the initial task can
    /// overlap, and the older response must not overwrite the newer.
    @State private var loadGeneration = 0

    var body: some View {
        VStack {
            HStack {
                Text(list.title).font(.headline).lineLimit(1)
                Spacer()
                Button(editing ? "完成" : "编辑") { editing.toggle() }
                Button("关闭") { dismiss() }
            }
            HStack {
                Button {
                    ImunSongQueue(songs).play()
                    dismiss()
                } label: { Label("播放全部", systemImage: "play.fill") }
                .disabled(songs.isEmpty)
                Spacer()
                Button { Task { await load() } } label: {
                    Label("刷新", systemImage: "arrow.clockwise")
                }.disabled(loading)
            }.font(.subheadline)
            if loading { ProgressView() }
            if !message.isEmpty {
                Text(message).font(.caption).foregroundStyle(.secondary)
            }
            if loaded && songs.isEmpty && !loading {
                Text("歌单还是空的。长按歌曲选择「添加到歌单」即可加入。")
                    .font(.caption).foregroundStyle(.secondary)
            }
            List {
                ForEach(songs, id: \.key) { song in
                    Button { ImunSongQueue(songs).play(song) } label: {
                        VStack(alignment: .leading, spacing: 3) {
                            Text(song.title).lineLimit(1)
                            Text(song.subtitle).font(.caption)
                                .foregroundStyle(.secondary).lineLimit(1)
                        }
                    }
                }
                .onDelete { offsets in deleteSongs(at: offsets) }
                .onMove { offsets, destination in
                    songs.move(fromOffsets: offsets, toOffset: destination)
                    saveOrder()
                }
            }
            .environment(\.editMode, .constant(editing ? .active : .inactive))
        }
        .padding().frame(minWidth: 300, minHeight: 360)
        .modifier(ToastOverlay())
        .task { await load() }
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
            songs = rows.filter { !deletedKeys.contains($0.key) }
            loaded = true
            message = ""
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
        deletedKeys.formUnion(removed.map(\.key))
        let revision = api.tokenRevision
        Task { @MainActor in
            do {
                for song in removed {
                    try await api.deleteSong(song, from: list.id)
                }
                guard revision == api.tokenRevision else { return }
                ToastCenter.shared.show("已从歌单移除")
            } catch is CancellationError {
                return
            } catch {
                guard revision == api.tokenRevision else { return }
                // The delete did not land: unmark so the reload
                // below shows the songs that are still there.
                deletedKeys.subtract(removed.map(\.key))
                message = error.localizedDescription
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
                    ordered.filter { !deletedKeys.contains($0.key) }, in: list.id)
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
