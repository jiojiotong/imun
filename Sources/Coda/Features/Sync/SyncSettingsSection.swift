import SwiftUI
import UniformTypeIdentifiers

struct SyncSettingsSection: View {
    @ObservedObject private var sync = SyncService.shared
    @State private var showDirectoryPicker = false
    @State private var connectionError: String?
    /// One enable/disable at a time: rapid toggling used to race an
    /// enable against a disable and could still pop the directory
    /// picker after the user had turned sync back off.
    @State private var isWorking = false

    private var errorMessage: String? { connectionError ?? sync.errorMessage }

    var body: some View {
        Section("iCloud") {
            #if os(tvOS)
            // Choosing the sync folder needs a file importer,
            // which tvOS does not have. Still surface the current
            // state and any error instead of hiding both.
            VStack(alignment: .leading, spacing: Theme.Spacing.small) {
                Text(sync.enabled && sync.connected
                     ? "同步已开启，接续播放可用。"
                     : "在 Apple TV 上无法选择同步文件夹，请在 iPhone、iPad 或 Mac 上开启同步。")
                    .font(Theme.Typography.caption)
                    .foregroundStyle(.secondary)
                if let error = errorMessage {
                    Text(error).font(Theme.Typography.caption).foregroundStyle(Theme.danger)
                }
            }
            #else
            VStack(alignment: .leading, spacing: Theme.Spacing.small) {
                Toggle("同步", isOn: Binding(
                    get: { sync.enabled },
                    set: { enabled in
                        guard !isWorking else { return }
                        isWorking = true
                        connectionError = nil
                        Task {
                            defer { isWorking = false }
                            if enabled {
                                do {
                                    let connected = try await sync.enable()
                                    if sync.enabled { showDirectoryPicker = !connected }
                                }
                                catch is CancellationError { return }
                                catch { connectionError = error.localizedDescription }
                            } else { await sync.disable() }
                        }
                    }
                ))
                .disabled(isWorking)
                Group {
                    #if os(macOS)
                    Text("在设备间接续播放，同步设置与登录账号。开启后请选择 iCloud Drive 中的文件夹，各设备选同一个")
                    #else
                    Text("在设备间接续播放，同步设置。开启后请选择 iCloud Drive 中的文件夹，各设备选同一个")
                    #endif
                }
                .font(Theme.Typography.caption)
                .foregroundStyle(.secondary)
            }
            if !sync.connected, sync.enabled || errorMessage != nil {
                Button("重新连接") {
                    showDirectoryPicker = true
                }
                .disabled(isWorking)
                #if os(macOS)
                .controlSize(.small)
                #endif
            }
            if let error = errorMessage {
                Text(error).font(Theme.Typography.caption).foregroundStyle(Theme.danger)
            }
            #endif
        }
        #if !os(tvOS)
        .fileImporter(isPresented: $showDirectoryPicker, allowedContentTypes: [.folder]) { result in
            switch result {
            case .success(let directory):
                // Connect joins the same one-at-a-time rule as the
                // toggle: toggling during a connect raced enable()
                // against it and popped the directory picker a
                // second time after the user had already picked.
                guard !isWorking else { return }
                isWorking = true
                connectionError = nil
                Task {
                    defer { isWorking = false }
                    await sync.connect(to: directory)
                }
            case .failure(let error):
                if (error as? CocoaError)?.code != .userCancelled {
                    connectionError = error.localizedDescription
                }
            }
        }
        #endif
    }
}
