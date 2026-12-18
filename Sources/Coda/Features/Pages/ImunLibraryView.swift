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
    @State private var listsLoaded = false
    /// A failed first load used to leave listsLoaded false forever:
    /// spinner spinning, create/list disabled, no way out but closing.
    @State private var loadFailed = false
    @State private var listTask: Task<Void, Never>?
    @State private var title = ""
    @State private var busy = false
    @State private var message = ""

    var body: some View {
        VStack {
            HStack {
                Text(track == nil ? "我的歌单" : "添加到歌单").font(.headline)
                Spacer()
                Button("关闭") { dismiss() }
            }
            if let track { Text(track.name).lineLimit(1) }
            HStack {
                TextField("新歌单名称", text: $title)
                Button(track == nil ? "创建" : "创建并添加") { perform(nil) }
                    .disabled(!listsLoaded || busy || title.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
            }.disabled(busy || !listsLoaded)
            if busy || (!listsLoaded && !loadFailed) { ProgressView() }
            if !message.isEmpty { Text(message).foregroundStyle(.secondary) }
            if loadFailed {
                Button("重试") { loadLists() }.disabled(busy)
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
            }.disabled(busy || !listsLoaded)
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
        lists = []; listsLoaded = false; loadFailed = false; message = ""
        guard api.isLoggedIn else { dismiss(); return }
        let revision = api.tokenRevision
        listTask = Task { @MainActor in
            do {
                let loaded = try await api.personalLists()
                guard !Task.isCancelled, revision == api.tokenRevision else { return }
                lists = loaded; listsLoaded = true
            } catch {
                guard !Task.isCancelled, revision == api.tokenRevision else { return }
                message = error.localizedDescription
                listsLoaded = false
                loadFailed = true
            }
        }
    }

    private func delete(_ list: ImunPersonalList) {
        let revision = api.tokenRevision
        busy = true
        message = ""
        Task { @MainActor in
            defer { busy = false }
            guard revision == api.tokenRevision else { return }
            do {
                try await api.deleteList(list.id)
                guard revision == api.tokenRevision else { return }
                lists.removeAll { $0.id == list.id }
            } catch { message = error.localizedDescription }
        }
    }

    private func perform(_ selected: ImunPersonalList?) {
        let revision = api.tokenRevision
        busy = true
        message = ""
        Task { @MainActor in
            defer { busy = false }
            guard revision == api.tokenRevision else { return }
            do {
                let list: ImunPersonalList
                if let track {
                    guard let song = PlatformMusicAPI.shared.imunItem(for: track.id) else {
                        message = "请从 imun 目录重新打开歌曲"; return
                    }
                    if let selected {
                        list = selected
                        try await api.addSong(song, to: list.id)
                    } else {
                        list = try await api.createList(title.trimmingCharacters(in: .whitespacesAndNewlines), with: song)
                    }
                    guard revision == api.tokenRevision else { return }
                    title = ""
                    lists.removeAll { $0.id == list.id }
                    lists.insert(list, at: 0)
                    ToastCenter.shared.show("已添加到「\(list.title)」")
                    dismiss()
                } else {
                    if let selected { list = selected }
                    else {
                        list = try await api.createList(title.trimmingCharacters(in: .whitespacesAndNewlines))
                        guard revision == api.tokenRevision else { return }
                        title = ""
                        lists.removeAll { $0.id == list.id }
                        lists.insert(list, at: 0)
                    }
                }
                if track == nil, selected != nil {
                    let songs = try await api.personalSongs(list.id)
                    guard revision == api.tokenRevision else { return }
                    guard !songs.isEmpty else { message = "歌单还是空的"; return }
                    ImunSongQueue(songs).play()
                    dismiss()
                }
            } catch { message = error.localizedDescription }
        }
    }
}
