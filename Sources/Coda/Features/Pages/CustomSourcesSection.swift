import SwiftUI

/// Settings → 音源: read-only list of the account's server-managed LX
/// sources. Sources are maintained in the admin backend and synced
/// after login; there is no local import, toggle, reorder, or delete
/// here. Enabled scripts are tried, top to bottom, before the
/// platform accounts when a track cannot play on its own platform.
struct CustomSourcesSection: View {
    @ObservedObject private var store = CustomSourceStore.shared
    @ObservedObject private var api = ImunServerAPI.shared
    @Environment(\.openURL) private var openURL

    var body: some View {
        Section {
            if store.sources.isEmpty {
                Text(api.isLoggedIn
                     ? String(localized: "服务器暂无音源，在管理后台导入后同步")
                     : String(localized: "登录 imun 账号后自动同步服务器音源"))
                    .foregroundStyle(.secondary)
            }
            ForEach(store.sources) { source in
                row(source)
                    // Server-managed sources are removed and ordered by
                    // account sync, never locally.
                    .deleteDisabled(true)
                    .moveDisabled(true)
            }
            Button { Task { await checkHealth() } } label: {
                Label("检测音源", systemImage: "magnifyingglass")
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .contentShape(Rectangle())
            }
            .modifier(AccountActionStyle())
            .disabled(store.sources.isEmpty || !store.hasEnabledSources || store.isCheckingHealth)
            if store.isCheckingHealth { ProgressView("正在检测音源…") }
        } header: {
            Text("音源")
        } footer: {
            Text("音源由服务器统一管理，在管理后台维护，登录后自动同步到本机。imun 不提供、也不推荐任何音源，脚本及其访问的服务由你自行选择并承担责任，请遵守所在地法律法规。")
        }
        .task { await store.loadEnabled() }
    }

    private func row(_ source: CustomSource) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            rowContent(source)
            if let notice = store.updateNotices[source.id] {
                VStack(alignment: .leading, spacing: 2) {
                    Text(notice.log)
                        .font(Theme.Typography.caption)
                        .foregroundStyle(.orange)
                        .lineLimit(3)
                    if let url = notice.url {
                        Button("查看更新") { openURL(url) }
                            .font(Theme.Typography.caption)
                            .buttonStyle(.borderless)
                    }
                }
            }
        }
        .contextMenu {
            Button {
                Task { await store.reload(source.id) }
            } label: {
                Label("重新加载", systemImage: "arrow.clockwise")
            }
        }
    }

    private func rowContent(_ source: CustomSource) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            HStack(spacing: 6) {
                availabilityDot(source)
                Text(source.name)
                if source.managedID != nil {
                    Text("服务器")
                        .font(Theme.Typography.caption)
                        .foregroundStyle(Theme.accent)
                        .padding(.horizontal, 6)
                        .padding(.vertical, 2)
                        .background(Capsule().fill(Theme.accent.opacity(0.15)))
                }
            }
            if let detail = Self.detail(source) {
                Text(detail)
                    .font(Theme.Typography.caption)
                    .foregroundStyle(.secondary)
            }
            status(source)
            healthResult(source)
            searchBadge(source)
        }
    }

    /// Green when the script loaded and declared platforms, red when it failed,
    /// gray (breathing while loading) when it is not loaded yet.
    private func availabilityDot(_ source: CustomSource) -> some View {
        let status = store.statuses[source.id] ?? .idle
        let (color, label): (Color, String) = {
            switch status {
            case .ready: return (.green, String(localized: "可用"))
            case .failed: return (.red, String(localized: "不可用"))
            case .loading: return (.gray, String(localized: "加载中…"))
            case .idle: return (.gray, String(localized: "未加载"))
            }
        }()
        return StatusDot(color: color, isChecking: status == .loading, help: label,
                         accessibilityLabel: String(localized: "音源状态：\(label)"))
    }

    @ViewBuilder
    private func status(_ source: CustomSource) -> some View {
        switch store.statuses[source.id] ?? .idle {
        case .loading:
            Text("正在加载…")
                .font(Theme.Typography.caption)
                .foregroundStyle(.secondary)
        case .failed(let message):
            Text(message)
                .font(Theme.Typography.caption)
                .foregroundStyle(.red)
                .lineLimit(3)
        case .idle, .ready:
            // Before load this is the server-declared capability seed;
            // loading overwrites it with the script's own declaration.
            if let summary = Self.capabilitySummary(source.capabilities) {
                Text(summary)
                    .font(Theme.Typography.caption)
                    .foregroundStyle(.secondary)
            }
        }
    }

    /// The last health-check outcome for this row, if a check has run.
    @ViewBuilder
    private func healthResult(_ source: CustomSource) -> some View {
        if let result = store.healthResults[source.id] {
            switch result.kind {
            case .ok:
                Text("检测正常 · \(result.message)")
                    .font(Theme.Typography.caption)
                    .foregroundStyle(Theme.accent)
            case .failed:
                Text("检测失败：\(result.message)")
                    .font(Theme.Typography.caption)
                    .foregroundStyle(.red)
                    .lineLimit(3)
            case .skipped:
                Text("未检测：\(result.message)")
                    .font(Theme.Typography.caption)
                    .foregroundStyle(.secondary)
            }
        }
    }

    /// Runs the health check and reports the counts in one toast.
    private func checkHealth() async {
        guard !store.isCheckingHealth else { return }
        let result = await store.checkHealth()
        var parts: [String] = []
        if result.ok > 0 { parts.append(String(localized: "\(result.ok) 个正常")) }
        if result.failed > 0 { parts.append(String(localized: "\(result.failed) 个失效")) }
        if result.skipped > 0 { parts.append(String(localized: "\(result.skipped) 个未检测")) }
        guard !parts.isEmpty else { return }
        ToastCenter.shared.show(parts.joined(separator: "，"))
    }

    /// "v1.2 · 作者"; versions already spelled with a leading v keep it once.
    static func detail(_ source: CustomSource) -> String? {
        let version = source.version.trimmingCharacters(in: .whitespaces)
        let versionText = version.isEmpty ? nil
            : (version.first.map { $0 == "v" || $0 == "V" } == true ? version : "v\(version)")
        let parts = [versionText, source.author.isEmpty ? nil : source.author].compactMap { $0 }
        return parts.isEmpty ? nil : parts.joined(separator: " · ")
    }

    /// Search badge: "支持搜索" when the script declares `search`
    /// (or `musicSearch`) on any platform, "仅换地址" when it only
    /// declares `musicUrl`. Seeded from the server declaration at
    /// sync time and corrected once the script loads; nothing shows
    /// while neither is known.
    @ViewBuilder
    private func searchBadge(_ source: CustomSource) -> some View {
        if let supports = store.supportsSearch[source.id] {
            Text(supports ? String(localized: "支持搜索") : String(localized: "仅换地址"))
                .font(Theme.Typography.caption)
                .foregroundStyle(supports ? Theme.accent : .secondary)
        }
    }

    private static let platformNames = ["wy": "网易云", "tx": "QQ 音乐", "kg": "酷狗", "kw": "酷我", "mg": "咪咕", "qs": "汽水"]

    /// "网易云、QQ 音乐 · 最高 flac".
    static func capabilitySummary(_ capabilities: [String: [String]]?) -> String? {
        guard let capabilities, !capabilities.isEmpty else { return nil }
        let order = ["wy", "tx", "kg", "kw", "mg", "qs"]
        let names = order.filter { capabilities[$0] != nil }.compactMap { platformNames[$0] }
        let best = CustomUnblockSource.tokenOrder.last { token in capabilities.values.contains { $0.contains(token) } }
        let platforms = names.joined(separator: "、")
        guard !platforms.isEmpty else { return best.map { "最高 \($0)" } }
        return platforms + (best.map { " · 最高 \($0)" } ?? "")
    }
}
