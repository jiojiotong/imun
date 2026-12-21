import Combine
import Foundation

/// Login state and the user's library: profile, liked track IDs, playlists.
@MainActor
final class AccountStore: ObservableObject {
    static let shared = AccountStore()

    @Published private(set) var provider = MusicProviderContext.shared.current
    @Published private(set) var sessionRevision = UUID()
    @Published var profile: UserProfile?
    @Published var likedTrackIDs: Set<Int> = []
    @Published var userPlaylists: [PlaylistSummary] = []
    @Published var likedAlbums: [AlbumSummary] = []
    @Published var likedArtists: [ArtistSummary] = []
    @Published var isBootstrapped = false

    var isLoggedIn: Bool { hasAuthCookie && profile != nil }
    private var currentAuthenticationFingerprint: String? {
        if provider == .netease { return NeteaseClient.shared.authenticationFingerprint }
        guard hasAuthCookie else { return nil }
        return "\(provider.rawValue):\(MusicProviderContext.shared.ticket)"
    }
    var hasAuthCookie: Bool {
        if ImunServerAPI.isConfigured { return false }
        switch provider {
        case .netease: return NeteaseClient.shared.isLoggedIn
        case .qq: return QQMusicAuth.shared.isLoggedIn
        case .qishui: return QishuiMusicAPI.shared.isLoggedIn
        case .bodian: return BodianMusicAPI.shared.isLoggedIn
        case .kugou: return KugouMusicAuth.shared.isLoggedIn
        }
    }
    var authenticatedAccountID: Int? {
        guard provider == .netease, isLoggedIn, profileBinding == currentAuthenticationFingerprint else { return nil }
        return profile?.userId
    }
    var vipType: Int { profile?.vipType ?? 0 }
    var displayUserID: String {
        switch provider {
        case .netease: return profile.map { String($0.userId) } ?? ""
        case .qq: return QQMusicAuth.shared.uin
        case .qishui: return QishuiMusicAPI.shared.userID
        case .bodian: return BodianMusicAPI.shared.userID
        case .kugou: return KugouMusicAuth.shared.userId
        }
    }
    var offlineScope: String? {
        if ImunServerAPI.isConfigured {
            return ImunServerAPI.shared.userID.map { "imun:\($0)" } ?? "guest"
        }
        guard hasAuthCookie else { return provider == .netease ? "guest" : "\(provider.rawValue):guest" }
        guard profileBinding == currentAuthenticationFingerprint else { return nil }
        return profile.map { "\(provider.rawValue):\($0.userId)" }
    }
    private let libraryRefresh = PanelRefreshGate()
    private let sublistsRefresh = PanelRefreshGate()
    @Published private(set) var sublistsError: String?
    @Published private(set) var libraryRevision = 0
    /// Changes for source-only likes do not alter the server liked set.
    /// Expose a separate revision so CarPlay and remote controls can refresh.
    @Published private(set) var localLikeRevision = 0
    private var mutationRevision = 0
    private var pendingLikes = 0
    private var pendingPlatformLikes: [Int: UUID] = [:]
    /// Calls from the player, control center and keyboard can arrive together.
    /// Keep a FIFO task per song so each toggle observes the previous result.
    /// Keyed by song identity in imun mode, not track id: the same
    /// song's NetEase and Qishui copies have different ids, and
    /// toggling both at once raced the favorites store's write
    /// guard into a "收藏正在更新" error instead of queueing.
    private var likeTasks: [String: Task<Void, Never>] = [:]
    private var likeTaskTokens: [String: UUID] = [:]
    private var profileBinding: String?
    private var bootstrapGeneration = 0
    private var playlistSyncTask: Task<Void, Never>?
    private var playlistSyncID = UUID()
    private var networkObserver: AnyCancellable?
    private var qqRenewalTask: Task<Void, Never>?

    var likedSongsPlaylist: PlaylistSummary? {
        if provider != .netease { return userPlaylists.first(where: \.isLikedSongsList) }
        return userPlaylists.first(where: \.isLikedSongsList) ?? userPlaylists.first
    }

    var createdPlaylists: [PlaylistSummary] {
        if provider == .qishui || provider == .qq || provider == .kugou || provider == .bodian {
            return userPlaylists.filter { !$0.isLikedSongsList && $0.subscribed == false }
        }
        guard let uid = profile?.userId else { return [] }
        return userPlaylists.filter { $0.creator?.userId == uid && !$0.isLikedSongsList }
    }

    var subscribedPlaylists: [PlaylistSummary] {
        if provider == .qishui || provider == .qq || provider == .kugou || provider == .bodian {
            return userPlaylists.filter(\.subscribed)
        }
        guard let uid = profile?.userId else { return [] }
        return userPlaylists.filter { $0.creator?.userId != uid }
    }

    private init() {
        if !ImunServerAPI.isConfigured, provider == .netease, let snapshot = AccountSnapshotStorage.shared.load(fingerprint: NeteaseClient.shared.authenticationFingerprint) {
            profile = snapshot.profile
            likedTrackIDs = snapshot.likedTrackIDs
            userPlaylists = snapshot.playlists
            profileBinding = snapshot.authenticationFingerprint
        }
        // A cached authenticated snapshot already identifies the scope. For a
        // signed-out launch, select the guest scope; if credentials exist but
        // the profile is not known yet, bootstrap will activate the real scope.
        if let scope = offlineScope {
            ImunLikedTracks.shared.activate(scope: scope)
        } else if !hasAuthCookie {
            ImunLikedTracks.shared.activate(scope: provider == .netease ? "guest" : "\(provider.rawValue):guest")
        }
    }

    func changeProvider(_ value: MusicProvider) async {
        bootstrapGeneration += 1
        cancelPlaylistSync()
        qqRenewalTask?.cancel()
        qqRenewalTask = nil
        provider = value
        sessionRevision = UUID()
        likeTasks.values.forEach { $0.cancel() }
        likeTasks.removeAll()
        likeTaskTokens.removeAll()
        pendingPlatformLikes = [:]
        pendingLikes = 0
        mutationRevision += 1
        profileBinding = nil
        profile = nil
        likedTrackIDs = []; userPlaylists = []; likedAlbums = []; likedArtists = []
        ImunLikedTracks.shared.activate(scope: offlineScope ?? "\(provider.rawValue):pending")
        libraryRefresh.invalidate(); sublistsRefresh.invalidate()
        SidebarResources.resetAccount()
        Task { await ImageCache.shared.accountDidChange() }
        PlayerService.shared.activateAccount(scope: offlineScope)
        DownloadManager.shared.activate(accountScope: offlineScope)
        await bootstrap()
    }

    /// Called at launch and after login succeeds.
    func bootstrap() async {
        // Source scripts live only on the server now; drop whatever
        // an older build synced or imported onto this device.
        CustomUnblockSource.purgeLegacyLocalSources()
        if ImunServerAPI.isConfigured {
            isBootstrapped = true
            await ImunFavoritesStore.shared.refresh()
            return
        }
        observeLibraryNetwork()
        if provider != .netease { await bootstrapPlatform(); return }
        bootstrapGeneration += 1
        let generation = bootstrapGeneration
        defer { if generation == bootstrapGeneration { isBootstrapped = true } }
        guard hasAuthCookie else { applyProfile(nil, binding: nil); return }
        if profileBinding != NeteaseClient.shared.authenticationFingerprint { applyProfile(nil, binding: nil) }
        await refreshCookieIfNeeded()
        guard generation == bootstrapGeneration, let binding = NeteaseClient.shared.authenticationFingerprint else { return }
        if profileBinding != binding { applyProfile(nil, binding: nil) }
        do {
            let fetched = try await NeteaseAPI.userAccount()
            guard generation == bootstrapGeneration, binding == NeteaseClient.shared.authenticationFingerprint else { return }
            applyProfile(fetched, binding: binding)
            saveSnapshot()
        } catch {
            return
        }
        try? MusicAccountManager.shared.rememberCurrent()
        await refreshLibrary()
    }

    func refreshLibrary(force: Bool = true) async {
        if ImunServerAPI.isConfigured { await ImunFavoritesStore.shared.refresh(); return }
        if provider != .netease { await refreshPlatformLibrary(force: force); return }
        guard let uid = authenticatedAccountID else { return }
        let authentication = NeteaseClient.shared.authenticationFingerprint
        let mutation = mutationRevision
        guard let ticket = libraryRefresh.begin(key: "\(uid):\(authentication ?? "")", lifetime: 300, force: force) else { return }
        var success = false
        defer { libraryRefresh.finish(ticket, success: success) }
        async let playlists = try? NeteaseAPI.userPlaylists(uid: uid)
        async let liked = try? NeteaseAPI.likedTrackIDs(uid: uid)
        let (fetchedPlaylists, fetchedLiked) = await (playlists, liked)
        guard libraryRefresh.accepts(ticket), mutation == mutationRevision, authenticatedAccountID == uid,
              authentication == NeteaseClient.shared.authenticationFingerprint else { return }
        userPlaylists = fetchedPlaylists ?? userPlaylists
        if let ids = fetchedLiked, pendingLikes == 0, likeTasks.isEmpty { likedTrackIDs = Set(ids) }
        success = fetchedPlaylists != nil && fetchedLiked != nil && pendingLikes == 0 && likeTasks.isEmpty
        saveSnapshot()
        syncPlaylistContents()
        if provider.supports(.collectionAlbums) || provider.supports(.collectionArtists) {
            Task { await refreshSublists(force: force) }
        }
    }

    private func observeLibraryNetwork() {
        guard networkObserver == nil else { return }
        networkObserver = DownloadManager.shared.$network.map(\.connected).removeDuplicates().dropFirst()
            .receive(on: DispatchQueue.main)
            .sink { [weak self] connected in
                guard let self else { return }
                if connected { Task { await self.refreshLibrary() } }
                else { self.cancelPlaylistSync() }
            }
    }

    private func cancelPlaylistSync() {
        playlistSyncID = UUID()
        playlistSyncTask?.cancel()
        playlistSyncTask = nil
    }

    private func syncPlaylistContents() {
        guard playlistSyncTask == nil, let scope = offlineScope, profile != nil else { return }
        let ticket = UUID()
        playlistSyncID = ticket
        let playlists = userPlaylists.sorted { $0.isLikedSongsList && !$1.isLikedSongsList }
        playlistSyncTask = Task(priority: .utility) { [weak self] in
            defer { if self?.playlistSyncID == ticket { self?.playlistSyncTask = nil } }
            for playlist in playlists {
                guard !Task.isCancelled, self?.offlineScope == scope else { return }
                let network = DownloadManager.shared.network
                guard !network.isKnown || network.connected else { return }
                let model = PlaylistContent(playlistID: playlist.id)
                await model.load(summary: playlist, background: true)
            }
        }
    }

    func refreshSublists(force: Bool = true) async {
        guard provider.supports(.collectionAlbums) || provider.supports(.collectionArtists), isLoggedIn else {
            likedAlbums = []; likedArtists = []
            return
        }
        guard let scope = offlineScope,
              let ticket = sublistsRefresh.begin(key: scope, lifetime: 300, force: force) else { return }
        var success = false
        defer { sublistsRefresh.finish(ticket, success: success) }
        async let albums = loadLikedAlbumsIfSupported()
        async let artists = loadLikedArtistsIfSupported()
        let (albumResult, artistResult) = await (albums, artists)
        guard sublistsRefresh.accepts(ticket), scope == offlineScope else { return }
        let fetchedAlbums = try? albumResult.get(), fetchedArtists = try? artistResult.get()
        success = fetchedAlbums != nil && fetchedArtists != nil
        // A provider that does not expose a collection type is a successful empty list.
        // An actual failed request retains its previous snapshot and displays retry state.
        let errors: [Error?] = [albumResult.failure, artistResult.failure]
        let expired = errors.contains { $0 is QQMusicSessionError }
        sublistsError = success ? nil : expired ? QQMusicSessionError.expired.localizedDescription : String(localized: "收藏加载失败，请重试")
        likedAlbums = fetchedAlbums ?? likedAlbums
        likedArtists = fetchedArtists ?? likedArtists
        libraryRevision += 1
    }

    private func loadLikedAlbumsIfSupported() async -> Result<[AlbumSummary], Error> {
        guard provider.supports(.collectionAlbums) else { return .success([]) }
        return await Self.attempt { try await NeteaseAPI.likedAlbums() }
    }

    private func loadLikedArtistsIfSupported() async -> Result<[ArtistSummary], Error> {
        guard provider.supports(.collectionArtists) else { return .success([]) }
        return await Self.attempt { try await NeteaseAPI.likedArtists() }
    }

    private static func attempt<T>(_ body: () async throws -> T) async -> Result<T, Error> {
        do { return .success(try await body()) } catch { return .failure(error) }
    }

    func invalidateLibrary() {
        mutationRevision += 1
        libraryRefresh.invalidate()
        sublistsRefresh.invalidate()
        libraryRevision += 1
    }

    func insertCreatedPlaylist(_ playlist: PlaylistSummary) {
        // A library fetch started before creation must not overwrite this result.
        libraryRefresh.invalidate()
        userPlaylists = [playlist] + userPlaylists.filter { $0.id != playlist.id }
    }

    func renameCreatedPlaylist(id: Int, name: String) {
        invalidateLibrary()
        if let index = userPlaylists.firstIndex(where: { $0.id == id }) { userPlaylists[index].name = name }
    }

    func removeCreatedPlaylist(id: Int) {
        invalidateLibrary()
        userPlaylists.removeAll { $0.id == id }
    }

    private var localLikeScope: String {
        offlineScope ?? "\(provider.rawValue):pending"
    }

    func imunSessionChanged() {
        guard ImunServerAPI.isConfigured else { return }
        // Login, logout and account switch: the previous account's
        // catalog snapshot and resident covers must not seed or
        // show for the next account.
        ImunCatalogSnapshotStore.clearAll()
        Task { await ImageCache.shared.accountDidChange() }
        likeTasks.values.forEach { $0.cancel() }
        likeTasks.removeAll()
        likeTaskTokens.removeAll()
        sessionRevision = UUID()
        PlayerService.shared.resetForMusicAccountChange()
        PlayerService.shared.activateAccount(scope: offlineScope)
        DownloadManager.shared.activate(accountScope: offlineScope)
        imunFavoritesChanged()
    }

    func imunFavoritesChanged() {
        localLikeRevision += 1
        NowPlayingManager.shared.refreshLikeState()
    }

    func isLiked(_ trackID: Int) -> Bool {
        if ImunServerAPI.isConfigured {
            guard let item = PlatformMusicAPI.shared.imunItem(for: trackID) else { return false }
            return ImunFavoritesStore.shared.contains(item)
        }
        if PlatformMusicAPI.shared.isSourceOnlyTrack(trackID) {
            return ImunLikedTracks.shared.isLiked(trackID, scope: localLikeScope)
        }
        return likedTrackIDs.contains(trackID)
    }

    /// Enqueue the toggle instead of dropping a second tap. The queue is per
    /// track, so independent songs can still mutate concurrently, while every
    /// request for one song observes the previous optimistic result.
    func toggleLike(trackID: Int) async {
        let session = sessionRevision
        let queueKey: String
        if ImunServerAPI.isConfigured,
           let item = PlatformMusicAPI.shared.imunItem(for: trackID) {
            queueKey = "song:\(LyricsMatching.normalized(item.title))|\(LyricsMatching.normalized(item.subtitle))"
        } else {
            queueKey = "track:\(trackID)"
        }
        let previous = likeTasks[queueKey]
        let token = UUID()
        let task = Task { @MainActor [weak self] in
            if let previous { await previous.value }
            guard let self, self.sessionRevision == session else { return }
            defer {
                if self.likeTaskTokens[queueKey] == token {
                    self.likeTasks[queueKey] = nil
                    self.likeTaskTokens[queueKey] = nil
                }
            }
            await self.performLikeToggle(trackID: trackID, session: session)
        }
        likeTasks[queueKey] = task
        likeTaskTokens[queueKey] = token
        await task.value
    }

    private func performLikeToggle(trackID: Int, session: UUID) async {
        if ImunServerAPI.isConfigured {
            guard let item = PlatformMusicAPI.shared.imunItem(for: trackID) else {
                ToastCenter.shared.show("请从公开歌单或搜索页重新打开歌曲")
                return
            }
            do { try await ImunFavoritesStore.shared.toggle(item) }
            catch is CancellationError { return }
            catch { ToastCenter.shared.show(error.localizedDescription) }
            return
        }
        // Source-only songs have no account endpoint. Their state is local and
        // scoped to the active provider/account so switching accounts cannot
        // make one account inherit another account's device-local like.
        if PlatformMusicAPI.shared.isSourceOnlyTrack(trackID) {
            let scope = localLikeScope
            ImunLikedTracks.shared.activate(scope: scope)
            _ = ImunLikedTracks.shared.toggle(trackID)
            localLikeRevision += 1
            libraryRevision += 1
            NowPlayingManager.shared.refreshLikeState()
            return
        }
        guard provider.supportsFavoriteChanges else { return }
        guard isLoggedIn else {
            ToastCenter.shared.show(String(localized: "登录后即可收藏歌曲"))
            return
        }
        guard pendingPlatformLikes[trackID] == nil else { return }
        pendingPlatformLikes[trackID] = session
        mutationRevision += 1
        pendingLikes += 1
        defer {
            // An account switch clears the map while the old network request
            // may still unwind. Only the operation that still owns this slot
            // may change the new account's counters or refresh gate.
            if pendingPlatformLikes[trackID] == session {
                pendingPlatformLikes[trackID] = nil
                pendingLikes = max(0, pendingLikes - 1)
                mutationRevision += 1
                libraryRefresh.invalidate()
            }
        }
        libraryRefresh.invalidate()
        let like = !likedTrackIDs.contains(trackID)
        let scope = offlineScope
        if like { likedTrackIDs.insert(trackID) } else { likedTrackIDs.remove(trackID) }
        do {
            try await NeteaseAPI.likeTrack(id: trackID, like: like)
        } catch {
            guard session == sessionRevision, scope == offlineScope else { return }
            if like { likedTrackIDs.remove(trackID) } else { likedTrackIDs.insert(trackID) }
            ToastCenter.shared.show(error.localizedDescription)
        }
        guard session == sessionRevision, scope == offlineScope else { return }
        saveSnapshot()
        libraryRevision += 1
        NowPlayingManager.shared.refreshLikeState()
    }

    /// Revoke by default. A login another device still offers is kept alive
    /// for it; sync still withdraws this device's record after sign-out.
    func logout() async throws {
        try MusicAccountManager.shared.forgetCurrent()
        PlayerService.shared.resetForMusicAccountChange()
        if provider != .netease {
            if provider == .qishui { try QishuiMusicAPI.shared.logout() }
            else if provider == .bodian { try BodianMusicAPI.shared.logout() }
            else if provider == .qq { QQMusicAuth.shared.logout() } else { KugouMusicAuth.shared.logout() }
            MusicProviderContext.shared.activate(provider)
            await changeProvider(provider)
            return
        }
        let cookies = NeteaseClient.shared.authenticationCookies()
        let revokeSession = SyncService.shared.shouldRevokeLoginSession(accountID: authenticatedAccountID)
        try NeteaseClient.shared.clearAuthCookies()
        bootstrapGeneration += 1
        AccountSnapshotStorage.shared.clear()
        applyProfile(nil, binding: nil)
        if revokeSession { try await NeteaseAPI.logout(detachedCookies: cookies) }
    }

    /// Verify a received session in isolation. A failed or superseded import must
    /// leave the current device's cookies, profile and library intact.
    func importLogin(accountID: Int, cookies: [String: String], authorization: () -> Bool) async throws {
        guard accountID > 0, cookies["MUSIC_U"]?.isEmpty == false else { throw SyncError.invalidRecord }
        guard authorization() else { throw CancellationError() }
        let generation = bootstrapGeneration
        let binding = NeteaseClient.shared.authenticationFingerprint
        let candidate = NeteaseClient(configuration: .ephemeral, persistsCookies: false)
        candidate.setCookies(cookies)
        guard let verified = try await NeteaseAPI.userAccount(using: candidate),
              verified.userId == accountID else { throw NeteaseAPIError.needLogin }
        guard authorization(), generation == bootstrapGeneration,
              binding == NeteaseClient.shared.authenticationFingerprint else { throw CancellationError() }
        try NeteaseClient.shared.replaceAuthentication(with: candidate.authenticationCookies())
        bootstrapGeneration += 1
        PlayerService.shared.suspendForAccountChange()
        UserDefaults.standard.removeObject(forKey: "auth.lastCookieRefresh")
        applyProfile(verified, binding: NeteaseClient.shared.authenticationFingerprint)
        saveSnapshot()
    }

    private func bootstrapPlatform() async {
        bootstrapGeneration += 1
        let generation = bootstrapGeneration
        defer { if generation == bootstrapGeneration { isBootstrapped = true } }
        guard hasAuthCookie else { applyProfile(nil, binding: nil); return }
        if provider == .qq {
            await QQMusicAuth.shared.refreshCredentialIfNeeded()
            guard generation == bootstrapGeneration, provider == .qq, hasAuthCookie else { return }
            scheduleQQCredentialRenewal()
        }
        guard let cached = platformProfile(), generation == bootstrapGeneration else { return }
        applyProfile(cached, binding: currentAuthenticationFingerprint)
        try? MusicAccountManager.shared.rememberCurrent()
        if provider == .qq || provider == .qishui {
            // 先用缓存资料显示，再向平台拉取真实昵称和头像
            let active = provider
            if active == .qq { await QQMusicAuth.shared.fetchProfile() } else { await QishuiMusicAPI.shared.refreshProfile() }
            guard generation == bootstrapGeneration, provider == active, hasAuthCookie else { return }
            if let refreshed = platformProfile(), refreshed != cached {
                applyProfile(refreshed, binding: currentAuthenticationFingerprint)
                try? MusicAccountManager.shared.rememberCurrent()
            }
        }
        await refreshPlatformLibrary(force: true)
        if generation == bootstrapGeneration, provider.supports(.collectionArtists) { await refreshSublists(force: true) }
    }

    /// Keeps the active QQ login alive: renews musickey ahead of expiry while the app runs.
    /// The sleep uses the continuous clock, so a check overdue after system sleep or app
    /// suspension fires as soon as the app runs again.
    private func scheduleQQCredentialRenewal() {
        qqRenewalTask?.cancel()
        qqRenewalTask = Task { [weak self] in
            let auth = QQMusicAuth.shared
            while !Task.isCancelled, let delay = auth.nextRenewalCheckDelay() {
                try? await Task.sleep(for: .seconds(delay))
                guard !Task.isCancelled, let self, self.provider == .qq, auth.isLoggedIn else { return }
                if await auth.refreshCredentialIfNeeded(), self.provider == .qq {
                    try? MusicAccountManager.shared.rememberCurrent()
                }
            }
        }
    }

    private func platformProfile() -> UserProfile? {
        let userID: String, nickname: String, avatar: String?
        switch provider {
        case .qishui: (userID, nickname, avatar) = (QishuiMusicAPI.shared.userID, QishuiMusicAPI.shared.nickname, QishuiMusicAPI.shared.credentials["avatar"])
        case .bodian: (userID, nickname, avatar) = (BodianMusicAPI.shared.userID, BodianMusicAPI.shared.nickname, BodianMusicAPI.shared.avatarURL)
        case .qq: (userID, nickname, avatar) = (QQMusicAuth.shared.uin, QQMusicAuth.shared.nickname, QQMusicAuth.shared.exportedCredentials["logo"])
        case .kugou, .netease: (userID, nickname, avatar) = (KugouMusicAuth.shared.userId, KugouMusicAuth.shared.nickname, KugouMusicAuth.shared.avatarURL?.absoluteString)
        }
        let vip = provider == .kugou ? KugouMusicAuth.shared.vipType : 0
        let id = PlatformMusicAPI.identifier(provider: provider, kind: "account", value: userID)
        var object: [String: Any] = ["userId": id, "nickname": nickname.isEmpty ? "\(provider.name)用户 \(userID)" : nickname, "vipType": vip]
        object["avatarUrl"] = avatar
        return try? PlatformMusicAPI.decode(UserProfile.self, object)
    }

    private func refreshPlatformLibrary(force: Bool) async {
        guard isLoggedIn else { return }
        let mutation = mutationRevision
        let ticket = MusicProviderContext.shared.ticket
        guard let refresh = libraryRefresh.begin(key: "\(ticket)", lifetime: 300, force: force) else { return }
        var success = false
        defer { libraryRefresh.finish(refresh, success: success) }
        do {
            let playlists = try await PlatformMusicAPI.shared.userPlaylists()
            try MusicProviderContext.shared.check(ticket)
            guard libraryRefresh.accepts(refresh) else { return }
            userPlaylists = playlists
            if provider == .qq {
                let favorites = try await PlatformMusicAPI.shared.favorites()
                try MusicProviderContext.shared.check(ticket)
                guard libraryRefresh.accepts(refresh), mutation == mutationRevision,
                      pendingPlatformLikes.isEmpty, likeTasks.isEmpty else { return }
                likedTrackIDs = Set(favorites.map(\.id))
            } else if let liked = playlists.first(where: \.isLikedSongsList) {
                let favorites = try await PlatformMusicAPI.shared.playlistDetail(id: liked.id).playlist.tracks
                try MusicProviderContext.shared.check(ticket)
                guard libraryRefresh.accepts(refresh), mutation == mutationRevision,
                      likeTasks.isEmpty,
                      (provider != .qishui && provider != .bodian) || pendingPlatformLikes.isEmpty else { return }
                likedTrackIDs = Set(favorites.map(\.id))
            } else if provider == .qishui {
                guard mutation == mutationRevision, pendingPlatformLikes.isEmpty, likeTasks.isEmpty else { return }
                likedTrackIDs = []
            }
            if provider == .qishui || provider == .qq || provider == .bodian { NowPlayingManager.shared.refreshLikeState() }
            success = true
            sublistsError = nil
            libraryRevision += 1
        } catch is CancellationError { return }
        catch { sublistsError = error.localizedDescription }
    }

    private func applyProfile(_ value: UserProfile?, binding: String?) {
        let oldID = profile?.userId
        profile = value
        profileBinding = binding
        if oldID != value?.userId {
            // Invalidate queued likes when logout/account replacement changes
            // the server scope. The old network call may still finish, but its
            // session token can no longer commit state into the new account.
            sessionRevision = UUID()
            likeTasks.values.forEach { $0.cancel() }
            likeTasks.removeAll()
            likeTaskTokens.removeAll()
            pendingPlatformLikes = [:]
            pendingLikes = 0
            mutationRevision += 1
            libraryRefresh.invalidate(); sublistsRefresh.invalidate()
            SidebarResources.resetAccount()
            sublistsError = nil
            libraryRevision += 1
            cancelPlaylistSync()
            likedTrackIDs = []
            userPlaylists = []
            likedAlbums = []
            likedArtists = []
            PlayerService.shared.activateAccount(scope: offlineScope)
        }
        if let scope = offlineScope {
            ImunLikedTracks.shared.activate(scope: scope)
        } else if !hasAuthCookie {
            ImunLikedTracks.shared.activate(scope: provider == .netease ? "guest" : "\(provider.rawValue):guest")
        }
        DownloadManager.shared.activate(accountScope: offlineScope)
    }

    private func saveSnapshot() {
        guard provider == .netease else { return }
        guard let profile, let binding = profileBinding, binding == NeteaseClient.shared.authenticationFingerprint else { return }
        try? AccountSnapshotStorage.shared.save(.init(authenticationFingerprint: binding, profile: profile,
                                                      likedTrackIDs: likedTrackIDs, playlists: userPlaylists, savedAt: Date()))
    }

    /// Refresh the login cookie at most once per calendar day.
    /// The day is recorded only after a successful refresh: it
    /// used to be stamped first, so one offline launch burned the
    /// whole day and the cookie silently aged toward expiry.
    /// A stored stamp in the future (clock moved back) also
    /// re-arms instead of suppressing refresh until it passes.
    private func refreshCookieIfNeeded() async {
        let key = "auth.lastCookieRefresh"
        let today = Calendar.current.startOfDay(for: .now).timeIntervalSince1970
        let last = UserDefaults.standard.double(forKey: key)
        guard last < today || last > today + 86_400 else { return }
        if await NeteaseAPI.refreshLogin() {
            UserDefaults.standard.set(today, forKey: key)
        }
    }
}

// MARK: - Toasts

struct Toast: Identifiable, Equatable {
    let id = UUID()
    let message: String
}

@MainActor
final class ToastCenter: ObservableObject {
    static let shared = ToastCenter()

    @Published var current: Toast?
    /// Bounded queue behind the visible toast. Rapid successive
    /// messages used to replace each other instantly, so the
    /// first (often the actual error) was never readable; an
    /// unbounded queue would replay stale messages long after
    /// they mattered, so pending is capped and the oldest
    /// pending message is dropped first.
    private var pending: [Toast] = []
    private var dismissTask: Task<Void, Never>?

    private init() {}

    func show(_ message: String) {
        let message = message.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !message.isEmpty else { return }
        // The same failure reported by several layers at once is
        // one toast, not three queued copies.
        if current?.message == message {
            // Re-reporting the visible message restarts its clock
            // instead of letting it vanish a moment later.
            if let current { present(current) }
            return
        }
        if pending.last?.message == message { return }
        let toast = Toast(message: message)
        guard current != nil else {
            present(toast)
            return
        }
        pending.append(toast)
        if pending.count > 2 { pending.removeFirst() }
    }

    private func present(_ toast: Toast) {
        current = toast
        dismissTask?.cancel()
        dismissTask = Task {
            try? await Task.sleep(for: .seconds(3))
            guard !Task.isCancelled else { return }
            if pending.isEmpty {
                current = nil
            } else {
                present(pending.removeFirst())
            }
        }
    }
}

private extension Result {
    var failure: Failure? { if case .failure(let error) = self { return error } else { return nil } }
}
