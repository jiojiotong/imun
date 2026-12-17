import Foundation
#if canImport(Combine)
import Combine
#endif

@MainActor
final class ImunFavoritesStore: ObservableObject {
    static let shared = ImunFavoritesStore()
    @Published private(set) var favorites: [ImunFavorite] = []
    @Published private(set) var isLoading = false
    @Published private(set) var errorMessage: String?
    private var snapshot: [String: ImunFavorite] = [:]
    private var writes = Set<String>()
    private var revision = UUID()
    private var loaded = false
    private var refreshTask: Task<Void, Never>?
    private var api: ImunServerAPI { .shared }

    func clear() {
        revision = UUID()
        refreshTask?.cancel()
        refreshTask = nil
        isLoading = false
        loaded = false
        writes.removeAll()
        snapshot.removeAll()
        favorites = []
        errorMessage = nil
    }

    func refresh() async {
        guard api.isLoggedIn else { clear(); return }
        if let refreshTask { await refreshTask.value; return }
        let id = UUID()
        revision = id
        let account = api.tokenRevision
        isLoading = true
        let task = Task { @MainActor [weak self] in
            guard let self else { return }
            defer {
                if self.revision == id {
                    self.refreshTask = nil
                    self.isLoading = false
                }
            }
            do {
                let rows = try await self.api.favorites()
                guard self.revision == id, self.api.tokenRevision == account else { return }
                var seen = Set<String>()
                let unique = rows.filter { seen.insert($0.key).inserted }
                self.snapshot = Dictionary(uniqueKeysWithValues: unique.map { ($0.key, $0) })
                self.favorites = unique
                self.loaded = true
                self.errorMessage = nil
                AccountStore.shared.imunFavoritesChanged()
            } catch {
                if self.revision == id && self.api.tokenRevision == account {
                    self.errorMessage = error.localizedDescription
                }
            }
        }
        refreshTask = task
        await task.value
    }

    /// A missing key is not the same as a confirmed non-favorite while the
    /// initial snapshot is still loading. Callers must disable destructive UI
    /// until this becomes true.
    var isReady: Bool { loaded && refreshTask == nil }
    func contains(_ item: ImunCatalogItem) -> Bool { snapshot[item.key] != nil }

    func toggle(_ item: ImunCatalogItem) async throws {
        guard api.isLoggedIn else { throw ImunAPIError.unauthorized }
        if !isReady {
            await refresh()
            if !isReady {
                throw ImunAPIError.server(errorMessage ?? "收藏还在加载，请稍后再试")
            }
        }
        let account = api.tokenRevision
        guard writes.insert(item.key).inserted else { return }
        defer { if api.tokenRevision == account { writes.remove(item.key) } }
        if !loaded { await refresh() }
        guard account == api.tokenRevision else { throw CancellationError() }
        guard loaded else { throw ImunAPIError.server(errorMessage ?? "暂时无法加载收藏") }
        let added: ImunFavorite?
        if let previous = snapshot[item.key] {
            do {
                try await api.removeFavorite(id: previous.id)
            } catch ImunAPIError.serverStatus(404, _) {
                // Never remove a replacement favorite added by another device.
                guard account == api.tokenRevision else { throw CancellationError() }
                revision = UUID()
                refreshTask?.cancel(); refreshTask = nil
                snapshot[item.key] = nil
                favorites.removeAll { $0.key == item.key }
                AccountStore.shared.imunFavoritesChanged()
                await refresh()
                return
            }
            added = nil
        } else {
            added = try await api.addFavorite(item)
        }
        guard account == api.tokenRevision else { throw CancellationError() }
        // A response started before this write may no longer describe the library.
        revision = UUID()
        refreshTask?.cancel()
        refreshTask = nil
        isLoading = false
        snapshot[item.key] = added
        var next = favorites.filter { $0.key != item.key }
        if let added { next.insert(added, at: 0) }
        favorites = next
        errorMessage = nil
        AccountStore.shared.imunFavoritesChanged()
    }
}
