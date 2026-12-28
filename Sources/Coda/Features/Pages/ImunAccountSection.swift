import SwiftUI
import UniformTypeIdentifiers
import ImageIO
#if os(iOS)
import PhotosUI
#endif

struct ImunAccountSection: View {
    @ObservedObject private var api = ImunServerAPI.shared
    @State private var email = ""
    @State private var password = ""
    @State private var displayName = ""
    @State private var registering = false
    @State private var busy = false
    @State private var error: String?
    @State private var confirmLogout = false
    @State private var submitTask: Task<Void, Never>?
    @State private var submitGeneration = 0
    @State private var showChangePassword = false
    @State private var currentPassword = ""
    @State private var newPassword = ""
    @State private var changingPassword = false
    private enum LoginField { case name, email, password }
    @FocusState private var loginField: LoginField?

    private var canSubmit: Bool {
        !busy
            && !email.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            && !password.isEmpty
            && (!registering
                || (password.unicodeScalars.count >= 10
                    && !displayName.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty))
    }

    private func startSubmit() {
        guard canSubmit else { return }
        busy = true
        error = nil
        submitTask?.cancel()
        submitGeneration += 1
        submitTask = Task { await submit() }
    }

    var body: some View {
        Section {
            if api.isLoggedIn {
                Label(api.email ?? "imun", systemImage: "person.crop.circle.fill")
                Button("修改密码") { showChangePassword = true }
                    .disabled(changingPassword)
                    .alert("修改 imun 密码", isPresented: $showChangePassword) {
                        SecureField("原密码", text: $currentPassword)
                        SecureField("新密码（至少 10 位）", text: $newPassword)
                        Button("保存") { changePassword() }
                            .disabled(currentPassword.isEmpty || newPassword.unicodeScalars.count < 10)
                        Button("取消", role: .cancel) {
                            currentPassword = ""
                            newPassword = ""
                        }
                    } message: {
                        Text("修改后其他设备会退出登录，本机保持登录。")
                    }
                if let error { Text(error).font(.caption).foregroundStyle(Theme.danger) }
                Button("退出登录", role: .destructive) { confirmLogout = true }
                    .disabled(changingPassword || busy)
                    .confirmationDialog("退出登录？", isPresented: $confirmLogout,
                                        titleVisibility: .visible) {
                        Button("退出登录", role: .destructive) { api.logout() }
                        Button("取消", role: .cancel) {}
                    } message: {
                        Text("收藏仍保存在你的 imun 账号中，重新登录即可查看。")
                    }
            } else {
                if registering {
                    TextField("名字", text: $displayName)
                        .textContentType(.name)
                        #if os(tvOS)
                        .frame(minHeight: 64)
                        #endif
                        .submitLabel(.next)
                        .focused($loginField, equals: .name)
                        .onSubmit { loginField = .email }
                        .onChange(of: displayName) { value in
                            if value.unicodeScalars.count > 32 {
                                displayName = ImunServerAPI.cappedScalars(value, 32)
                            }
                        }
                }
                TextField("邮箱", text: $email)
                    .textContentType(.username)
                    .autocorrectionDisabled()
                    #if os(tvOS)
                    .frame(minHeight: 64)
                    #endif
                    .submitLabel(.next)
                    .focused($loginField, equals: .email)
                    .onSubmit { loginField = .password }
                    #if os(iOS) || os(tvOS)
                    .textInputAutocapitalization(.never)
                    .keyboardType(.emailAddress)
                    #endif
                SecureField(registering ? "设置密码（至少 10 位）" : "密码", text: $password)
                    .textContentType(registering ? .newPassword : .password)
                    #if os(tvOS)
                    .frame(minHeight: 64)
                    #endif
                    .submitLabel(.go)
                    .focused($loginField, equals: .password)
                    .onSubmit { startSubmit() }
                if let error { Text(error).font(.caption).foregroundStyle(Theme.danger) }
                Button(action: startSubmit) {
                    HStack {
                        if busy { ProgressView() }
                        Text(registering ? "注册并登录" : "登录")
                    }.frame(maxWidth: .infinity)
                }
                .buttonStyle(.borderedProminent)
                .tint(Theme.accent)
                // Guard in startSubmit, never disable: disabling
                // the focused submit button mid-login dropped
                // tvOS focus to nowhere.
                .opacity(canSubmit ? 1 : 0.45)
                Button(registering ? "已有账号，去登录" : "创建 imun 账号") {
                    guard !busy else { return }
                    registering.toggle()
                    error = nil
                }
                .buttonStyle(.borderless)
                .tvFocusLift()
                .opacity(busy ? 0.45 : 1)
            }
        } header: {
            Text("imun 账号")
        } footer: {
            Text("收藏保存在你的 imun 账号中，可在其他设备上登录查看。")
        }
        #if os(tvOS)
        // Land on the email field; Select opens the keyboard.
        .defaultFocus($loginField, .email)
        #endif
        .onDisappear {
            submitTask?.cancel()
            if !api.isLoggedIn { api.cancelAuthentication() }
        }
    }

    private func changePassword() {
        guard !changingPassword else { return }
        changingPassword = true
        error = nil
        let current = currentPassword
        let new = newPassword
        currentPassword = ""
        newPassword = ""
        let userID = api.userID
        Task { @MainActor in
            defer { changingPassword = false }
            do {
                try await api.changePassword(current: current, new: new)
                guard api.userID == userID else { return }
                ToastCenter.shared.show("imun 密码已修改")
            } catch is CancellationError {
                return
            } catch {
                guard api.userID == userID else { return }
                self.error = error.localizedDescription
            }
        }
    }

    @MainActor private func submit() async {
        // Only the current submit may clear busy/submitTask: a
        // cancelled predecessor finishing after a re-appearance
        // used to nil the new task and re-enable the button
        // mid-login, allowing a double submit.
        let generation = submitGeneration
        defer {
            if generation == submitGeneration {
                busy = false; submitTask = nil
            }
        }
        guard !Task.isCancelled else { return }
        do {
            try await api.authenticate(email: email.trimmingCharacters(in: .whitespacesAndNewlines), password: password,
                                       register: registering,
                                       displayName: displayName)
            password = ""
        } catch is CancellationError { return }
        catch {
            if generation == submitGeneration {
                self.error = error.localizedDescription
            }
        }
    }
}

struct ImunLoginSheet: View {
    @ObservedObject private var api = ImunServerAPI.shared
    @Environment(\.dismiss) private var dismiss
    var body: some View {
        NavigationStack {
            Form { ImunAccountSection() }
                .pageFormRows()
                .pageFormStyle()
                .tvContentWidth(900)
                .navigationTitle("登录 imun")
                .toolbar {
                    ToolbarItem(placement: .cancellationAction) { Button("关闭") { dismiss() } }
                }
        }
        // Toasts raised while the login sheet is up must render above
        // the sheet, not on the covered root overlay.
        .modifier(ToastOverlay())
        .onChange(of: api.isLoggedIn) { value in if value { dismiss() } }
    }
}

/// The imun account block on the library ("我的") page, in the
/// monochrome language of that page: ink avatar disc with the
/// account initial, name over email, quiet text actions. Login,
/// registration, password change and logout all live here;
/// Settings no longer carries an imun account section.
/// (ImunAccountSection above stays for onboarding and the login
/// sheet other pages prompt with.)
struct ImunAccountPanel: View {
    /// Sync state/action for the small icon after the account name;
    /// the library page owns refreshing favorites and playlists.
    var isSyncing = false
    var onSync: () -> Void = {}
    @ObservedObject private var api = ImunServerAPI.shared
    @Environment(\.colorScheme) private var colorScheme
    @State private var email = ""
    @State private var password = ""
    @State private var registering = false
    @State private var busy = false
    @State private var error: String?
    @State private var confirmLogout = false
    @State private var submitTask: Task<Void, Never>?
    @State private var submitGeneration = 0
    @State private var showChangePassword = false
    @State private var currentPassword = ""
    @State private var newPassword = ""
    @State private var changingPassword = false
    @State private var displayName = ""
    @State private var showRename = false
    @State private var renameText = ""
    @State private var renameBusy = false
    @State private var showAvatarMenu = false
    @State private var avatarBusy = false
    /// Latest photo pick; avatarBusy only covers the upload, so
    /// a slow first pick loading behind a second pick used to
    /// land last and overwrite the newer avatar.
    @State private var avatarPickGeneration = 0
    /// Decoded avatar, cached by byte identity: avatarImage used
    /// to re-decode the JPEG on every body pass.
    @State private var decodedAvatar: (data: Data, image: Image)?
    private enum LoginField { case name, email, password }
    @FocusState private var loginField: LoginField?
    #if os(iOS)
    @State private var photoItem: PhotosPickerItem?
    @State private var showPhotoPicker = false
    #elseif os(macOS)
    @State private var showFileImporter = false
    #endif

    var body: some View {
        VStack(alignment: .leading, spacing: Theme.Spacing.control) {
            accountRow
            if api.isLoggedIn {
                accountActions
            } else {
                loginForm
            }
            if let error {
                Text(error).font(.caption).foregroundStyle(Theme.danger)
                    .padding(.horizontal, Theme.Layout.contentInset)
            }
        }
        .onChange(of: api.isLoggedIn) { _ in
            // A fresh login/logout starts from a clean form, not the
            // previous account's register mode or error. The email
            // stayed prefilled after logout, inviting a login (or
            // a registration) under the previous account's address.
            registering = false
            displayName = ""
            email = ""
            password = ""
            currentPassword = ""
            newPassword = ""
            renameText = ""
            error = nil
        }
        .task(id: api.avatarData) {
            guard let data = api.avatarData else {
                decodedAvatar = nil
                return
            }
            if decodedAvatar?.data == data { return }
            #if os(iOS) || os(tvOS)
            if let image = UIImage(data: data) {
                decodedAvatar = (data, Image(uiImage: image))
            } else { decodedAvatar = nil }
            #else
            if let image = NSImage(data: data) {
                decodedAvatar = (data, Image(nsImage: image))
            } else { decodedAvatar = nil }
            #endif
        }
        .alert("修改 imun 密码", isPresented: $showChangePassword) {
            SecureField("原密码", text: $currentPassword)
            SecureField("新密码（至少 10 位）", text: $newPassword)
            Button("保存") { changePassword() }
                .disabled(currentPassword.isEmpty || newPassword.unicodeScalars.count < 10)
            Button("取消", role: .cancel) {
                currentPassword = ""
                newPassword = ""
            }
        } message: {
            Text("修改后其他设备会退出登录，本机保持登录。")
        }
        .confirmationDialog("退出登录？", isPresented: $confirmLogout,
                            titleVisibility: .visible) {
            Button("退出登录", role: .destructive) { api.logout() }
            Button("取消", role: .cancel) {}
        } message: {
            Text("收藏仍保存在你的 imun 账号中，重新登录即可查看。")
        }
        .alert("修改名字", isPresented: $showRename) {
            TextField("名字", text: $renameText)
                .onChange(of: renameText) { value in
                    if value.unicodeScalars.count > 32 {
                        renameText = ImunServerAPI.cappedScalars(value, 32)
                    }
                }
            Button("保存") { rename() }
                .disabled(renameText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
            Button("取消", role: .cancel) {}
        }
        .confirmationDialog("头像", isPresented: $showAvatarMenu,
                            titleVisibility: .visible) {
            // tvOS has neither PhotosUI nor a file importer; the
            // avatar can still be reset to the default there.
            #if !os(tvOS)
            Button("更换头像") {
                #if os(iOS)
                showPhotoPicker = true
                #else
                showFileImporter = true
                #endif
            }
            #endif
            if api.hasAvatar {
                Button("恢复默认头像", role: .destructive) { removeAvatar() }
            }
            Button("取消", role: .cancel) {}
        }
        #if os(iOS)
        .photosPicker(isPresented: $showPhotoPicker, selection: $photoItem,
                      matching: .images)
        .onChange(of: photoItem) { item in
            guard let item else { return }
            photoItem = nil
            avatarPickGeneration += 1
            let pick = avatarPickGeneration
            let expectedUserID = api.userID
            Task { @MainActor in
                if let data = try? await item.loadTransferable(type: Data.self) {
                    guard pick == avatarPickGeneration else { return }
                    await uploadAvatar(data, expectedUserID: expectedUserID)
                } else if pick == avatarPickGeneration, api.userID == expectedUserID {
                    // An account switch during the load must not
                    // land this error on the next account's panel.
                    error = "无法读取这张图片"
                }
            }
        }
        #elseif os(macOS)
        .fileImporter(isPresented: $showFileImporter,
                      allowedContentTypes: [.image]) { result in
            if case .failure = result {
                error = "无法读取这张图片"
            } else if case .success(let urls) = result, let url = urls.first {
                let scoped = url.startAccessingSecurityScopedResource()
                defer { if scoped { url.stopAccessingSecurityScopedResource() } }
                if let data = try? Data(contentsOf: url) {
                    let expectedUserID = api.userID
                    Task { @MainActor in await uploadAvatar(data, expectedUserID: expectedUserID) }
                } else {
                    error = "无法读取这张图片"
                }
            }
        }
        #endif
        .onDisappear {
            submitTask?.cancel()
            if !api.isLoggedIn { api.cancelAuthentication() }
        }
    }

    private var accountRow: some View {
        HStack(spacing: 16) {
            Button {
                if api.isLoggedIn { showAvatarMenu = true }
            } label: {
                avatarImage
                    .frame(width: 72, height: 72)
                    .clipShape(Circle())
                    .overlay {
                        if avatarBusy {
                            ProgressView().tint(.white)
                                .frame(maxWidth: .infinity, maxHeight: .infinity)
                                .background(.black.opacity(0.35), in: Circle())
                        }
                    }
            }
            .buttonStyle(.plain)
            .tvFocusLift()
            #if os(tvOS)
            .disabled(!api.isLoggedIn || avatarBusy || !api.hasAvatar)
            #else
            .disabled(!api.isLoggedIn || avatarBusy)
            #endif
            .accessibilityLabel(api.isLoggedIn ? "更换头像" : "头像")
            VStack(alignment: .leading, spacing: 5) {
                if let email = api.email {
                    HStack(spacing: 6) {
                        Button {
                            renameText = api.displayName ?? ""
                            showRename = true
                        } label: {
                            Text(api.displayName ?? displayName(email))
                                .font(.title.bold()).lineLimit(1)
                                .foregroundStyle(.primary)
                                .frame(minHeight: 44)
                                .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                        .tvFocusLift()
                        .disabled(renameBusy)
                        .accessibilityLabel("修改名字")
                        syncButton
                    }
                    Text(email)
                        .font(.subheadline).foregroundStyle(.secondary)
                        .lineLimit(1).truncationMode(.middle)
                } else {
                    Text("未登录").font(.title.bold()).lineLimit(1)
                    Text("登录后同步收藏")
                        .font(.subheadline).foregroundStyle(.secondary).lineLimit(1)
                }
            }
            Spacer(minLength: 0)
        }
        .padding(.horizontal, Theme.Layout.contentInset)
    }

    /// Small sync icon right after the account name; spins while
    /// favorites/playlists refresh.
    private var syncButton: some View {
        // Guard, never disable: disabling the focused sync
        // button mid-sync dropped tvOS focus to nowhere.
        Button {
            guard !isSyncing else { return }
            onSync()
        } label: {
            Group {
                if isSyncing {
                    ProgressView().controlSize(.small).tint(.secondary)
                } else {
                    Image(systemName: "arrow.triangle.2.circlepath")
                        .font(.system(size: 15, weight: .medium))
                        .foregroundStyle(.secondary)
                }
            }
            .frame(width: 44, height: 44)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .tvFocusLift()
        .accessibilityLabel(isSyncing ? "正在同步收藏" : "同步收藏")
    }

    /// Custom avatar when set, otherwise the imun icon.
    @ViewBuilder
    private var avatarImage: some View {
        if let decodedAvatar, decodedAvatar.data == api.avatarData {
            decodedAvatar.image.resizable().scaledToFill()
        } else {
            #if os(iOS) || os(tvOS)
            Image("ImunLogo").resizable().scaledToFill()
            #else
            Image(nsImage: NSApp.applicationIconImage)
                .resizable().scaledToFill()
            #endif
        }
    }

    private func rename() {
        // Two renames in flight raced: the older response could
        // land last and the panel showed a name the server no
        // longer held (or vice versa).
        guard !renameBusy else { return }
        let name = renameText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !name.isEmpty, name != api.displayName else { return }
        renameBusy = true
        let userID = api.userID
        Task { @MainActor in
            defer { renameBusy = false }
            do {
                try await api.updateDisplayName(name)
                guard api.userID == userID else { return }
                error = nil
                ToastCenter.shared.show("名字已修改")
            } catch is CancellationError {
                // Account switched mid-request: the send layer
                // cancels, and its error must not land on the
                // next account's panel.
                return
            } catch {
                guard api.userID == userID else { return }
                self.error = error.localizedDescription
            }
        }
    }

    private func removeAvatar() {
        guard !avatarBusy else { return }
        avatarBusy = true
        let userID = api.userID
        Task { @MainActor in
            defer { avatarBusy = false }
            do {
                try await api.deleteAvatar()
                guard api.userID == userID else { return }
                error = nil
            } catch is CancellationError {
                return
            } catch {
                guard api.userID == userID else { return }
                self.error = error.localizedDescription
            }
        }
    }

    /// Downsize/crop to a 512px square JPEG before upload so the
    /// stored avatar stays small whatever the source photo was.
    @MainActor private func uploadAvatar(_ data: Data, expectedUserID: Int?) async {
        guard !avatarBusy else { return }
        let userID = expectedUserID
        guard api.userID == userID else { return }
        avatarBusy = true
        defer { avatarBusy = false }
        // Thumbnail-decode + PNG encode + render ran on the main
        // actor: the busy spinner never got a frame and the whole
        // page froze for the decode of a large photo.
        #if os(iOS) || os(tvOS)
        let jpeg = await Task.detached(priority: .userInitiated) {
            Self.avatarJPEG(data)
        }.value
        #else
        // NSImage/NSGraphicsContext drawing stays on the main
        // actor; the bounded thumbnail decode above already
        // caps the work there.
        let jpeg = Self.avatarJPEG(data)
        #endif
        guard let jpeg else {
            if api.userID == userID { error = "无法读取这张图片" }
            return
        }
        guard api.userID == userID else { return }
        do {
            try await api.uploadAvatar(jpeg)
            guard api.userID == userID else { return }
            error = nil
            ToastCenter.shared.show("头像已更新")
        } catch is CancellationError {
            return
        } catch {
            guard api.userID == userID else { return }
            self.error = error.localizedDescription
        }
    }

    nonisolated private static func avatarJPEG(_ rawData: Data) -> Data? {
        // Thumbnail-decode first: a 50MP original was fully
        // decoded (twice, with the renderer) for a 512px avatar.
        let data = boundedImageData(rawData) ?? rawData
        #if os(iOS) || os(tvOS)
        guard let image = UIImage(data: data) else { return nil }
        let side: CGFloat = 512
        guard image.size.width > 0, image.size.height > 0 else { return nil }
        let scale = max(side / image.size.width, side / image.size.height)
        let size = CGSize(width: min(image.size.width * scale, side * 8),
                          height: min(image.size.height * scale, side * 8))
        let format = UIGraphicsImageRendererFormat()
        format.scale = 1
        let rendered = UIGraphicsImageRenderer(
            size: CGSize(width: side, height: side), format: format).image { _ in
            image.draw(in: CGRect(x: (side - size.width) / 2,
                                  y: (side - size.height) / 2,
                                  width: size.width, height: size.height))
        }
        return rendered.jpegData(compressionQuality: 0.82)
        #else
        guard let image = NSImage(data: data),
              let tiff = image.tiffRepresentation,
              let bitmap = NSBitmapImageRep(data: tiff) else { return nil }
        let side = 512
        guard image.size.width > 0, image.size.height > 0 else { return nil }
        let scale = max(CGFloat(side) / image.size.width,
                        CGFloat(side) / image.size.height)
        let width = Int(min(image.size.width * scale, CGFloat(side * 8)))
        let height = Int(min(image.size.height * scale, CGFloat(side * 8)))
        guard let resized = NSBitmapImageRep(
            bitmapDataPlanes: nil, pixelsWide: side, pixelsHigh: side,
            bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true,
            isPlanar: false, colorSpaceName: .deviceRGB,
            bytesPerRow: 0, bitsPerPixel: 0) else { return nil }
        NSGraphicsContext.saveGraphicsState()
        NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: resized)
        bitmap.draw(in: NSRect(x: (side - width) / 2, y: (side - height) / 2,
                               width: width, height: height))
        NSGraphicsContext.restoreGraphicsState()
        return resized.representation(using: .jpeg,
                                      properties: [.compressionFactor: 0.82])
        #endif
    }

    nonisolated private static func boundedImageData(_ data: Data) -> Data? {
        guard let source = CGImageSourceCreateWithData(
                data as CFData, [kCGImageSourceShouldCache: false] as CFDictionary),
              let bitmap = CGImageSourceCreateThumbnailAtIndex(source, 0, [
                kCGImageSourceCreateThumbnailFromImageAlways: true,
                kCGImageSourceCreateThumbnailWithTransform: true,
                kCGImageSourceThumbnailMaxPixelSize: 1024,
                kCGImageSourceShouldCacheImmediately: true,
              ] as CFDictionary) else { return nil }
        let output = NSMutableData()
        guard let destination = CGImageDestinationCreateWithData(
                output as CFMutableData, UTType.png.identifier as CFString, 1, nil) else { return nil }
        CGImageDestinationAddImage(destination, bitmap, nil)
        guard CGImageDestinationFinalize(destination) else { return nil }
        return output as Data
    }

    /// Email prefix as the display name; the full address stays
    /// visible underneath.
    private func displayName(_ email: String) -> String {
        let prefix = email.split(separator: "@").first.map(String.init) ?? email
        return prefix.isEmpty ? email : prefix
    }

    /// Two equal-width quiet actions above a hairline, centred in
    /// their halves with a vertical hairline between, no filled
    /// buttons.
    private var accountActions: some View {
        VStack(spacing: 0) {
            HStack(spacing: 0) {
                Button("修改密码") { showChangePassword = true }
                    .frame(maxWidth: .infinity, minHeight: 48)
                    .contentShape(Rectangle())
                    .tvFocusLift()
                    .disabled(changingPassword)
                Rectangle().fill(Theme.Mono.hairline(colorScheme))
                    .frame(width: 0.5, height: 20)
                Button("退出登录") { confirmLogout = true }
                    .frame(maxWidth: .infinity, minHeight: 48)
                    .contentShape(Rectangle())
                    .tvFocusLift()
                    .disabled(changingPassword || renameBusy || avatarBusy)
            }
            .font(.subheadline)
            .foregroundStyle(.primary)
            .buttonStyle(.plain)
            .tvFocusLift()
            .padding(.vertical, 2)
            Rectangle().fill(Theme.Mono.hairline(colorScheme)).frame(height: 0.5)
        }
        .padding(.horizontal, Theme.Layout.contentInset)
    }

    private var loginForm: some View {
        VStack(spacing: Theme.Spacing.control) {
            if registering {
                field(isFocused: loginField == .name) {
                    TextField("名字", text: $displayName)
                        .textContentType(.name)
                        .onChange(of: displayName) { value in
                            if value.unicodeScalars.count > 32 {
                                displayName = ImunServerAPI.cappedScalars(value, 32)
                            }
                        }
                        .submitLabel(.next)
                        .focused($loginField, equals: .name)
                        .onSubmit { loginField = .email }
                }
            }
            field(isFocused: loginField == .email) {
                TextField("邮箱", text: $email)
                    .textContentType(.username)
                    .autocorrectionDisabled()
                    .submitLabel(.next)
                    .focused($loginField, equals: .email)
                    .onSubmit { loginField = .password }
                    #if os(iOS) || os(tvOS)
                    .textInputAutocapitalization(.never)
                    .keyboardType(.emailAddress)
                    #endif
            }
            field(isFocused: loginField == .password) {
                SecureField(registering ? "设置密码（至少 10 位）" : "密码", text: $password)
                    .textContentType(registering ? .newPassword : .password)
                    .submitLabel(.go)
                    .focused($loginField, equals: .password)
                    .onSubmit {
                        guard canSubmit else { return }
                        busy = true
                        error = nil
                        submitTask?.cancel()
                        submitGeneration += 1
                        submitTask = Task { await submit() }
                    }
            }
            Button {
                // Guard, never disable: disabling the focused
                // submit button mid-login dropped tvOS focus.
                guard canSubmit else { return }
                busy = true
                error = nil
                submitTask?.cancel()
                submitGeneration += 1
                submitTask = Task { await submit() }
            } label: {
                HStack(spacing: Theme.Spacing.small) {
                    if busy { ProgressView().tint(Theme.Mono.background(colorScheme)) }
                    Text(registering ? "注册并登录" : "登录")
                        .font(.subheadline.weight(.semibold))
                }
                .foregroundStyle(Theme.Mono.background(colorScheme))
                .frame(maxWidth: .infinity)
                .frame(height: 52)
                .background {
                    RoundedRectangle(cornerRadius: Theme.Radius.panel, style: .continuous)
                        .fill(Color.primary)
                }
                .contentShape(RoundedRectangle(cornerRadius: Theme.Radius.panel, style: .continuous))
            }
            .buttonStyle(.plain)
            .tvFocusLift()
            .opacity(canSubmit ? 1 : 0.45)
            Button(registering ? "已有账号，去登录" : "创建 imun 账号") {
                guard !busy else { return }
                registering.toggle()
                error = nil
            }
            .font(.subheadline.weight(.medium))
            .foregroundStyle(.primary)
            .frame(minHeight: 44)
            .contentShape(Rectangle())
            .buttonStyle(.plain)
            .tvFocusLift()
            .opacity(busy ? 0.45 : 1)
        }
        .padding(.horizontal, Theme.Layout.contentInset)
        // TV: a centred sign-in column, not fields spanning the panel.
        .tvContentWidth(760)
        #if os(tvOS)
        // Land on the email field; Select opens the keyboard.
        .defaultFocus($loginField, .email)
        #endif
    }

    private func field<Content: View>(isFocused: Bool,
                                      @ViewBuilder content: () -> Content) -> some View {
        let shape = RoundedRectangle(cornerRadius: Theme.Radius.panel, style: .continuous)
        return content()
            .padding(.horizontal, Theme.Spacing.component)
            .frame(minHeight: TVLayout.isTV ? 64 : 52)
            .background { tileBackground(shape) }
            // Plain fields draw no tvOS focus platter; ring the tile.
            .tvFocusStroke(isFocused, cornerRadius: Theme.Radius.panel)
    }

    /// Warm quiet fill matching the mode tiles.
    @ViewBuilder
    private func tileBackground(_ shape: RoundedRectangle) -> some View {
        shape.fill(Theme.Mono.fill(colorScheme))
            .overlay(shape.strokeBorder(Theme.Mono.hairline(colorScheme), lineWidth: 0.5))
    }

    private func changePassword() {
        guard !changingPassword else { return }
        changingPassword = true
        error = nil
        let current = currentPassword
        let new = newPassword
        currentPassword = ""
        newPassword = ""
        let userID = api.userID
        Task { @MainActor in
            defer { changingPassword = false }
            do {
                try await api.changePassword(current: current, new: new)
                guard api.userID == userID else { return }
                ToastCenter.shared.show("imun 密码已修改")
            } catch is CancellationError {
                return
            } catch {
                guard api.userID == userID else { return }
                self.error = error.localizedDescription
            }
        }
    }

    private var canSubmit: Bool {
        !busy
            && !email.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            && !password.isEmpty
            && (!registering
                || (password.unicodeScalars.count >= 10
                    && !displayName.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty))
    }

    @MainActor private func submit() async {
        // Only the current submit may clear busy/submitTask: a
        // cancelled predecessor finishing after a re-appearance
        // used to nil the new task and re-enable the button
        // mid-login, allowing a double submit.
        let generation = submitGeneration
        defer {
            if generation == submitGeneration {
                busy = false; submitTask = nil
            }
        }
        guard !Task.isCancelled else { return }
        do {
            try await api.authenticate(email: email.trimmingCharacters(in: .whitespacesAndNewlines), password: password,
                                       register: registering,
                                       displayName: displayName)
            password = ""
        } catch is CancellationError { return }
        catch {
            if generation == submitGeneration {
                self.error = error.localizedDescription
            }
        }
    }
}
