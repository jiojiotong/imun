import SwiftUI

struct AboutSections: View {
    private let info = AppAboutInfo()

    var body: some View {
        Section {
            AboutHeader(info: info)
            LabeledContent { Text(info.version) } label: { Label("版本", systemImage: "number") }
                #if !os(tvOS)
                .textSelection(.enabled)
                #endif
            // The build number was parsed but never shown, so a bug
            // report could not say which build it came from.
            LabeledContent { Text(info.build) } label: { Label("构建", systemImage: "hammer") }
                #if !os(tvOS)
                .textSelection(.enabled)
                #endif
            LabeledContent { Text(info.developer) } label: { Label("开发者", systemImage: "person") }
                #if !os(tvOS)
                .textSelection(.enabled)
                #endif
            if let commit = info.commit {
                LabeledContent { Text(commit) } label: { Label("提交", systemImage: "arrow.triangle.branch") }
                    #if !os(tvOS)
                    .textSelection(.enabled)
                    #endif
            }
            AboutUpdateRows()
            if let url = info.websiteURL {
                AboutLinkRow(title: "官网", systemImage: "globe", detail: AppAboutInfo.displayAddress(url), url: url)
            }
            // The licenses destination was registered in
            // Navigation but nothing ever pushed it: the page
            // (AGPL text + third-party notices) was unreachable.
            NavigationLink(value: Destination.openSourceLicenses) {
                Label("开源许可与致谢", systemImage: "doc.text")
            }

        } header: {
            Text("关于")
        }
    }
}

private struct AboutUpdateRows: View {
    @EnvironmentObject private var settings: SettingsManager
    #if os(macOS)
    @ObservedObject private var updater = UpdaterManager.shared
    #endif

    @ViewBuilder
    var body: some View {
        #if os(tvOS)
        // No sideload updater on tvOS; updates come from the App Store.
        EmptyView()
        #else
        Toggle(isOn: $settings.autoCheckUpdates) {
            Label("启动时自动检查更新", systemImage: "clock.arrow.circlepath")
        }
        Button {
            #if os(iOS)
            IOSUpdater.shared.check(interactive: true)
            #else
            updater.checkForUpdates()
            #endif
        } label: {
            Label("检查更新", systemImage: "arrow.triangle.2.circlepath")
                .frame(maxWidth: .infinity, alignment: .leading)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        #if os(macOS)
        .disabled(!updater.canCheckForUpdates)
        #endif
        #if os(macOS)
        if !updater.isConfigured {
            Text("此构建未配置自动更新，请从 GitHub Releases 手动下载新版。")
                .font(Theme.Typography.caption)
                .foregroundStyle(.secondary)
        }
        #endif
        #endif
    }
}

private struct AboutHeader: View {
    let info: AppAboutInfo

    var body: some View {
        VStack(spacing: 10) {
            AppIconImage()
                .frame(width: 72, height: 72)
                .accessibilityHidden(true)
            Text(info.name)
                .font(.title2.bold())
            Text("多平台音乐客户端")
                .font(.subheadline)
                .foregroundStyle(.secondary)
        }
        .frame(maxWidth: .infinity)
        .padding(.vertical, 8)
        .accessibilityElement(children: .combine)
    }
}

private struct AppIconImage: View {
    var body: some View {
        #if os(macOS)
        Image(nsImage: NSApp.applicationIconImage)
            .resizable()
            .scaledToFit()
        #elseif os(tvOS)
        // tvOS icons are layered brand assets; CFBundleIcons
        // lookup finds nothing and fell back to a music note.
        Image("ImunLogo")
            .resizable()
            .scaledToFit()
            .clipShape(RoundedRectangle(cornerRadius: 16, style: .continuous))
        #else
        if let icon = Self.primaryIcon {
            Image(uiImage: icon)
                .resizable()
                .scaledToFit()
                .clipShape(RoundedRectangle(cornerRadius: 16, style: .continuous))
        } else {
            Image(systemName: "music.note")
                .font(.system(size: 40, weight: .semibold))
                .foregroundStyle(.tint)
        }
        #endif
    }

    #if os(iOS)
    private static let primaryIcon: UIImage? = {
        for key in ["CFBundleIcons", "CFBundleIcons~ipad"] {
            guard let icons = Bundle.main.object(forInfoDictionaryKey: key) as? [String: Any],
                  let primary = icons["CFBundlePrimaryIcon"] as? [String: Any],
                  let name = (primary["CFBundleIconFiles"] as? [String])?.last,
                  let image = UIImage(named: name) else { continue }
            return image
        }
        return nil
    }()
    #endif
}

private struct AboutLinkRow: View {
    let title: LocalizedStringKey
    let systemImage: String
    let detail: String?
    let url: URL

    var body: some View {
        #if os(tvOS)
        // tvOS has no browser to open the link in; show the
        // address as plain text instead of a dead focus stop.
        HStack(spacing: 12) {
            Label(title, systemImage: systemImage)
            Spacer(minLength: 8)
            if let detail {
                Text(detail)
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                    .truncationMode(.middle)
            }
        }
        .tvFocusableText()
        #else
        Link(destination: url) {
            HStack(spacing: 12) {
                Label(title, systemImage: systemImage)
                Spacer(minLength: 8)
                if let detail {
                    Text(detail)
                        .font(.subheadline)
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                        .truncationMode(.middle)
                }
                Image(systemName: "arrow.up.right")
                    .font(.caption)
                    .foregroundStyle(.tertiary)
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityHint(Text(url.absoluteString))
        #endif
    }
}

/// imun's own licenses plus the acknowledgement index from ThirdPartyNotices.
struct OpenSourceLicensesView: View {
    private let info = AppAboutInfo()
    private let groups = BundledLegalDocument.thirdPartyNotices.text.map(ThirdPartyNotices.parse) ?? []
    @State private var document: BundledLegalDocument?
    @Environment(\.openURL) private var openURL

    var body: some View {
        Form {
            Group {
                Section {
                    documentRow(.license, title: "imun", license: "GNU AGPL v3.0")
                    documentRow(.copying, title: "GNU GPL v3.0", license: "LGPL 引用的通用条款")
                    documentRow(.thirdPartyNotices, title: "第三方声明", license: "完整的引用说明与修改记录")
                } header: {
                    Text("许可证")
                }

                ForEach(Array(groups.enumerated()), id: \.offset) { _, group in
                    Section(LocalizedStringKey(group.title)) {
                        ForEach(Array(group.entries.enumerated()), id: \.offset) { _, entry in
                            ProjectRow(entry: entry)
                        }
                    }
                }

                if groups.isEmpty, let url = info.fileURL("ThirdPartyNotices/README.md") {
                    Section("致谢") {
                        AboutLinkRow(title: "在 GitHub 查看第三方声明", systemImage: "doc.text.magnifyingglass", detail: nil, url: url)
                    }
                }

                Section {
                    Text("感谢以上开源项目及其作者。各项目的许可证以其仓库中的文本为准。")
                        .font(Theme.Typography.caption)
                        .foregroundStyle(.secondary)
                        .tvFocusableText()
                }
            }
            .pageFormRows()
        }
        .pageFormStyle()
        // TV: same reading column as Settings, not full panel width.
        .tvContentWidth(1150)
        .nativeTabBarScrolling()
        .navigationTitle("开源许可与致谢")
        #if os(iOS) || os(tvOS)
        #if !os(tvOS)
        .navigationBarTitleDisplayMode(.inline)
        #endif
        #endif
        .sheet(item: $document) { LegalDocumentSheet(document: $0) }
    }

    private func documentRow(_ doc: BundledLegalDocument, title: LocalizedStringKey, license: LocalizedStringKey) -> some View {
        Button {
            if doc.bundleURL != nil {
                document = doc
            } else if let url = info.fileURL(doc.rawValue) {
                openURL(url)
            }
        } label: {
            HStack {
                VStack(alignment: .leading, spacing: 3) {
                    Text(title)
                    Text(license)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                Spacer()
                Image(systemName: "chevron.right")
                    .font(.caption)
                    .foregroundStyle(.tertiary)
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
    }
}

private struct ProjectRow: View {
    let entry: ThirdPartyNoticeEntry

    var body: some View {
        #if os(tvOS)
        // Plain text row: without a focus stop the remote could
        // never walk (or scroll) the acknowledgement list.
        content(showsArrow: false)
            .tvFocusableText()
        #else
        if let url = entry.url {
            Link(destination: url) { content(showsArrow: true) }
                .buttonStyle(.plain)
        } else {
            content(showsArrow: false)
        }
        #endif
    }

    private func content(showsArrow: Bool) -> some View {
        HStack {
            VStack(alignment: .leading, spacing: 3) {
                Text(verbatim: entry.name)
                if let license = entry.license {
                    Text(LocalizedStringKey(license))
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
            }
            Spacer()
            if showsArrow {
                Image(systemName: "arrow.up.right")
                    .font(.caption)
                    .foregroundStyle(.tertiary)
            }
        }
        .contentShape(Rectangle())
    }
}

private struct LegalDocumentSheet: View {
    let document: BundledLegalDocument
    @Environment(\.dismiss) private var dismiss

    #if os(tvOS)
    private var paragraphs: [String] {
        let text = document.text
            ?? String(localized: "无法读取这份文档，请在 GitHub 仓库中查看。")
        return text.components(separatedBy: "\n\n")
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }
    }
    #endif

    var body: some View {
        NavigationStack {
            ScrollView {
                // A bundled file that exists but cannot be read as
                // UTF-8 used to open as a blank sheet.
                #if os(tvOS)
                // One huge Text has no focus stop, so the remote
                // could never scroll it; walk paragraph by paragraph.
                LazyVStack(alignment: .leading, spacing: 10) {
                    ForEach(Array(paragraphs.enumerated()), id: \.offset) { _, paragraph in
                        Text(verbatim: paragraph)
                            .font(.system(.footnote, design: .monospaced))
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .tvFocusableText()
                    }
                }
                .padding()
                .tvContentWidth(1050)
                #else
                Text(verbatim: document.text
                     ?? String(localized: "无法读取这份文档，请在 GitHub 仓库中查看。"))
                    .font(.system(.footnote, design: .monospaced))
                    .textSelection(.enabled)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding()
                #endif
            }
            .navigationTitle(Text(verbatim: document.rawValue))
            #if os(iOS) || os(tvOS)
            #if !os(tvOS)
            .navigationBarTitleDisplayMode(.inline)
            #endif
            #endif
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("完成") { dismiss() }
                }
            }
        }
        #if os(macOS)
        .frame(minWidth: 480, minHeight: 520)
        #endif
    }
}
