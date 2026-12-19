import SwiftUI

struct ImunAccountSection: View {
    @ObservedObject private var api = ImunServerAPI.shared
    @State private var email = ""
    @State private var password = ""
    @State private var registering = false
    @State private var busy = false
    @State private var error: String?
    @State private var confirmLogout = false
    @State private var submitTask: Task<Void, Never>?
    @State private var showChangePassword = false
    @State private var currentPassword = ""
    @State private var newPassword = ""
    @State private var changingPassword = false

    var body: some View {
        Section {
            if api.isLoggedIn {
                Label(api.email ?? "imun", systemImage: "person.crop.circle.fill")
                Button("修改密码") { showChangePassword = true }
                    .alert("修改 imun 密码", isPresented: $showChangePassword) {
                        SecureField("原密码", text: $currentPassword)
                        SecureField("新密码（至少 10 位）", text: $newPassword)
                        Button("保存") { changePassword() }
                            .disabled(currentPassword.isEmpty || newPassword.count < 10)
                        Button("取消", role: .cancel) {
                            currentPassword = ""
                            newPassword = ""
                        }
                    } message: {
                        Text("修改后其他设备会退出登录，本机保持登录。")
                    }
                if let error { Text(error).font(.caption).foregroundStyle(.red) }
                Button("退出登录", role: .destructive) { confirmLogout = true }
                    .confirmationDialog("退出登录？", isPresented: $confirmLogout,
                                        titleVisibility: .visible) {
                        Button("退出登录", role: .destructive) { api.logout() }
                        Button("取消", role: .cancel) {}
                    } message: {
                        Text("收藏仍保存在你的 imun 账号中，重新登录即可查看。")
                    }
            } else {
                TextField("邮箱", text: $email)
                    .textContentType(.username)
                    .autocorrectionDisabled()
                    #if os(iOS)
                    .textInputAutocapitalization(.never)
                    .keyboardType(.emailAddress)
                    #endif
                SecureField(registering ? "设置密码（至少 10 位）" : "密码", text: $password)
                    .textContentType(registering ? .newPassword : .password)
                if let error { Text(error).font(.caption).foregroundStyle(.red) }
                Button {
                    busy = true
                    error = nil
                    submitTask?.cancel()
                    submitTask = Task { await submit() }
                } label: {
                    HStack {
                        if busy { ProgressView() }
                        Text(registering ? "注册并登录" : "登录")
                    }.frame(maxWidth: .infinity)
                }
                .buttonStyle(.borderedProminent)
                .disabled(busy || email.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || password.isEmpty)
                Button(registering ? "已有账号，去登录" : "创建 imun 账号") {
                    registering.toggle()
                    error = nil
                }
                .buttonStyle(.borderless)
                .disabled(busy)
            }
        } header: {
            Text("imun 账号")
        } footer: {
            Text("收藏保存在你的 imun 账号中，可在其他设备上登录查看。")
        }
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
        Task { @MainActor in
            defer { changingPassword = false }
            do {
                try await api.changePassword(current: current, new: new)
                ToastCenter.shared.show("imun 密码已修改")
            } catch is CancellationError {
                return
            } catch {
                self.error = error.localizedDescription
            }
        }
    }

    @MainActor private func submit() async {
        defer { busy = false; submitTask = nil }
        guard !Task.isCancelled else { return }
        do {
            try await api.authenticate(email: email, password: password, register: registering)
            password = ""
        } catch is CancellationError { return }
        catch { self.error = error.localizedDescription }
    }
}

struct ImunLoginSheet: View {
    @ObservedObject private var api = ImunServerAPI.shared
    @Environment(\.dismiss) private var dismiss
    var body: some View {
        NavigationStack {
            Form { ImunAccountSection() }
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
