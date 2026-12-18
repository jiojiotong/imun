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
                    Button { perform(list) } label: {
                        Label(list.title, systemImage: track == nil ? "play.fill" : "plus")
                    }
                    .contextMenu {
                        Button("删除歌单", role: .destructive) { delete(list) }
                    }
                }
                .onDelete { offsets in
                    for offset in offsets where lists.indices.contains(offset) { delete(lists[offset]) }
                }
            }.disabled(busy)
        }.padding().frame(minWidth: 280, minHeight: 300)
        // Presented as a sheet from the library and the player; toasts
        // raised here must render above the sheet, not on the root.
        .modifier(ToastOverlay())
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
                            list = try await api.createList(name, with: song)
                            feedback = "已创建歌单「\(list.title)」并添加歌曲"
                        } else {
                            // Degrade to an empty list rather than
                            // refusing the create the user asked for.
                            list = try await api.createList(name)
                            feedback = "已创建空歌单「\(list.title)」，当前歌曲来源无法识别，未能加入"
                        }
                        guard revision == api.tokenRevision else { return }
                        title = ""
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
                    let list = try await api.createList(name)
                    guard revision == api.tokenRevision else { return }
                    title = ""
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
