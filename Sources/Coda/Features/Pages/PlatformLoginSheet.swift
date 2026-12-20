#if os(macOS)
import SwiftUI
import CoreImage.CIFilterBuiltins

struct PlatformLoginSheet: View {
    let provider: MusicProvider
    /// Adds the scanned account to the list instead of switching to it.
    var addsAccount = false
    @Environment(\.dismiss) private var dismiss
    @EnvironmentObject private var account: AccountStore
    @State private var image: PlatformImage?
    @State private var qqChannel = QQMusicLoginChannel.qq
    @State private var status = "正在获取二维码…"
    @State private var statusIsError = false
    @State private var refresh = UUID()
    @State private var isSaving = false
    @StateObject private var qishuiAuth = QishuiMusicAPI(diagnostics: true)
    @StateObject private var qqAuth = QQMusicAuth(persistsSession: false)
    @State private var pending: PendingQR?
    @State private var isWaiting = false
    /// Stage shown in error text: 取二维码 / 等待扫码 / 保存账号.
    @State private var loginStage = "取二维码"
    /// Credentials confirmed by scan but not yet saved; kept so a save-step
    /// 502 only retries saving instead of forcing a rescan.
    @State private var pendingSave: (credentials: [String: String], nickname: String)?
    @Environment(\.scenePhase) private var scenePhase
    #if os(iOS)
    @State private var backgroundTask = UIBackgroundTaskIdentifier.invalid
    #endif

    var body: some View {
        ScrollView {
        VStack(spacing: Theme.Spacing.section) {
            Text(addsAccount ? "添加\(provider.name)账号" : "登录\(provider.name)").font(Theme.Typography.sectionTitle)
                .padding(.top, Theme.Spacing.section)
            if provider == .qq {
                Picker("扫码方式", selection: $qqChannel) {
                    ForEach(QQMusicLoginChannel.allCases) { Text($0.name).tag($0) }
                }
                .pickerStyle(.segmented)
                .padding(.horizontal)
                .disabled(isSaving)
                .onChange(of: qqChannel) { _ in
                    // Switching channel mints a fresh code; returning from the
                    // official app must not (see login()).
                    pending = nil
                    refresh = UUID()
                }
            }
            Text(provider == .qishui ? "请使用已登录的汽水音乐 App 扫码并确认登录" : provider == .bodian ? "请使用波点音乐 App 扫码并确认登录" : provider == .qq ? "请使用\(qqChannel.name)扫描二维码并确认登录" : "请使用酷狗音乐扫描二维码并确认登录")
                .font(Theme.Typography.caption).foregroundStyle(.secondary).multilineTextAlignment(.center)
            LoginQRCodeFrame(image: image) { EmptyView() }
            #if os(iOS)
            if image != nil, let singleDeviceHint {
                Text(singleDeviceHint)
                    .font(Theme.Typography.caption).foregroundStyle(.tertiary).multilineTextAlignment(.center)
                    .padding(.horizontal, Theme.Layout.contentInset)
            }
            #endif
            Text(status).font(Theme.Typography.caption).foregroundStyle(statusIsError ? Theme.danger : .secondary).multilineTextAlignment(.center)
            if pendingSave != nil {
                Button("重试保存账号") {
                    guard let save = pendingSave else { return }
                    Task { await finish(credentials: save.credentials, nickname: save.nickname) }
                }
                .buttonStyle(.borderedProminent).tint(Theme.accentDeep).controlSize(.small)
                .disabled(isSaving)
            }
            Button("刷新二维码") {
                // An explicit refresh is the only path that discards the
                // pending code; a task restart must reuse it (see login()).
                pending = nil
                refresh = UUID()
            }
                .buttonStyle(.plain).font(Theme.Typography.caption).foregroundStyle(Theme.accent)
                .disabled(isSaving)
            Button("取消") {
                // The QR flow is cancelled only by an explicit tap here, never
                // by the sheet disappearing while the user is in the official
                // app to scan (see onDisappear).
                if provider == .qishui { qishuiAuth.cancelLogin() }
                if provider == .bodian, case .bodian(let key) = pending { BodianMusicAPI.shared.cancelLogin(key) }
                dismiss()
            }
                .buttonStyle(.plain).font(Theme.Typography.caption).foregroundStyle(.secondary)
                .padding(.bottom, Theme.Spacing.section).disabled(isSaving)
        }
        .frame(width: 320)
        .interactiveDismissDisabled(isSaving)
        .task(id: refresh) { await login() }
        .onDisappear {
            // Do NOT cancel the QR flow here: this also fires when the sheet
            // disappears while the user is in the official app to scan, and
            // cancelling then orphans the confirmation they just gave (the
            // next task restart would mint a fresh code and wait on it
            // forever). Cancellation happens only on the 取消 button.
            // Same reason swipe-dismiss does not call cancelLogin: onDisappear cannot tell "went to scan" from "walked away", so a dismissed sheet's code is left to expire naturally (harmless — nobody polls it).
            #if os(iOS)
            endBackgroundTask()
            #endif
        }
        .onChange(of: scenePhase) { phase in
            #if os(iOS)
            updateBackgroundTask(for: phase)
            #endif
            if phase == .active { resumeIfNeeded() }
        }
        .sheet(isPresented: Binding(get: { qishuiAuth.verificationWebView != nil }, set: { if !$0 { qishuiAuth.cancelVerification() } })) {
            if let web = qishuiAuth.verificationWebView {
                QishuiSecurityVerificationView(webView: web, onCancel: { qishuiAuth.cancelVerification() })
            }
        }
        }
    }
    /// The QR a poll or wait loop is attached to; kept across app switches so
    /// returning from the official app resumes the same code instead of a new one.
    private enum PendingQR: Equatable {
        case qq
        case kugou(String)
        case bodian(String)
        case qqMusic(QQMusicAdditionalLogin.MusicAppQR)
        /// Qishui poll token plus the scan URL the QR image was drawn from,
        /// so a resumed poll can re-show the same code.
        case qishui(String, String)
    }

    private enum PollResult {
        case waiting, scanned, expired
        case error(String)
        case success([String: String], String)
    }

    /// Consecutive transient failures tolerated while the app is backgrounded.
    private static let maxTransientFailures = 15

    private func login() async {
        isWaiting = true
        defer { isWaiting = false }
        do {
            if provider == .qishui { try await loginQishui(); return }
            if provider == .qq, qqChannel == .wechat {
                image = nil
                let result = try await QQMusicAdditionalLogin.wechat(onImage: { data in
                    image = PlatformImage(data: data)
                    status = "等待使用微信扫码"
                    statusIsError = false
                }, onScanned: {
                    status = "已扫码，请在微信中确认"
                    statusIsError = false
                })
                try Task.checkCancellation()
                await finish(credentials: result.credentials, nickname: result.nickname)
                return
            }
            // Reuse the pending code whenever one exists: the login task can
            // restart while the user is in the official app (scene or view
            // lifecycle), and minting a fresh code then would orphan the scan
            // the user just confirmed — the new code would wait forever while
            // the server holds the confirmation for the old one. Only an
            // explicit 刷新二维码 / channel switch clears pending (see body).
            let qr: PendingQR
            if let pending {
                qr = pending
            } else {
                // Hide the previous code while fetching: showing a stale QR
                // here would let the user scan a code this task is about to
                // replace (the old login() reset did this; the reuse change
                // must not drop it for the mint-new path).
                image = nil
                status = "正在获取二维码…"
                statusIsError = false
                loginStage = "取二维码"
                qr = try await withTransientRetry { try await makeQR() }
                try Task.checkCancellation()
                pending = qr
            }
            loginStage = "等待扫码"
            if case .qqMusic(let app) = qr { try await waitQQMusic(app) } else { try await poll(qr) }
        } catch is CancellationError { return }
        catch {
            if !Task.isCancelled {
                status = "\(loginStage)失败：\(error.localizedDescription)"
                statusIsError = true
            }
        }
    }

    /// Bounded retry for transient failures (network blips, gateway 5xx):
    /// 3 attempts total, 1s then 2s apart. Final answers are not retried.
    private func withTransientRetry<T>(_ operation: () async throws -> T) async throws -> T {
        var attempt = 0
        while true {
            do { return try await operation() }
            catch is CancellationError { throw CancellationError() }
            catch let error where Self.isTransient(error) && attempt < 2 {
                attempt += 1
                try await Task.sleep(for: .seconds(attempt))
            }
        }
    }

    private func makeQR() async throws -> PendingQR {
        if provider == .qq, qqChannel == .qqmusic {
            // Shown on subscription, so a scan is never missed before the topic is live.
            return .qqMusic(try await QQMusicAdditionalLogin.createMusicAppQR())
        }
        if provider == .qq {
            let data = try await qqAuth.fetchQRCode()
            try Task.checkCancellation()
            image = PlatformImage(data: data)
            status = "等待扫码"
            statusIsError = false
            return .qq
        }
        if provider == .bodian {
            let qr = try await BodianMusicAPI.shared.qrCode()
            try Task.checkCancellation()
            image = Self.qrImage(qr.scanURL.absoluteString)
            status = "等待使用波点音乐扫码"
            statusIsError = false
            return .bodian(qr.key)
        }
        let qr = try await KugouMusicAPI.shared.qrKey()
        try Task.checkCancellation()
        image = Self.qrImage(qr.url)
        status = "等待扫码"
        statusIsError = false
        return .kugou(qr.key)
    }

    /// Polls the QQ / KuGou QR, riding out network errors from being backgrounded.
    private func poll(_ qr: PendingQR) async throws {
        var failures = 0
        while !Task.isCancelled {
            try await Task.sleep(for: .seconds(3))
            let result: PollResult
            do {
                result = try await pollOnce(qr)
                failures = 0
            } catch is CancellationError {
                throw CancellationError()
            } catch {
                failures += 1
                if failures >= Self.maxTransientFailures { throw error }
                continue
            }
            try Task.checkCancellation()
            switch result {
            case .waiting: status = "等待扫码"
            statusIsError = false
            case .scanned: status = "已扫码，请在\(provider == .qq ? "QQ" : provider == .bodian ? "波点音乐" : "酷狗音乐")中确认"
            statusIsError = false
            case .expired: pending = nil; image = nil; status = "二维码已过期，请刷新"; statusIsError = true; return
            case .error(let message): pending = nil; image = nil; status = message; statusIsError = true; return
            case .success(let credentials, let nickname):
                pending = nil
                await finish(credentials: credentials, nickname: nickname)
                return
            }
        }
    }

    private func pollOnce(_ qr: PendingQR) async throws -> PollResult {
        switch qr {
        case .qq:
            switch try await qqAuth.poll() {
            case .waiting: return .waiting
            case .scanned: return .scanned
            case .expired: return .expired
            case .error(let message): return .error(message)
            case .success(let nickname): return .success(qqAuth.exportedCredentials, nickname)
            }
        case .kugou(let key):
            switch try await KugouMusicAPI.shared.pollQR(key: key) {
            case .waiting: return .waiting
            case .scanned: return .scanned
            case .expired: return .expired
            case .error(let message): return .error(message)
            case .success(let credentials): return .success(credentials, credentials["nickname"] ?? "酷狗音乐用户")
            }
        case .bodian(let key):
            switch try await BodianMusicAPI.shared.pollQRCode(key) {
            case .waiting: return .waiting
            case .scanned: return .scanned
            case .expired: return .expired
            case .confirmed(let credentials): return .success(credentials, credentials["nickname"] ?? "波点音乐用户")
            }
        case .qqMusic:
            return .error("QQ 音乐 App 二维码不支持轮询")
        case .qishui:
            // Qishui has its own poll loop (loginQishui); this is only here
            // for exhaustiveness.
            return .error("汽水音乐二维码不支持轮询")
        }
    }

    /// Waits on the QQ Music App QR, reconnecting with the same code after the
    /// socket drops (e.g. while the user confirms in QQ Music on this device).
    private func waitQQMusic(_ qr: QQMusicAdditionalLogin.MusicAppQR) async throws {
        var failures = 0
        var scanned = false
        while true {
            if qr.isExpired { pending = nil; image = nil; status = "二维码已过期，请刷新"; statusIsError = true; return }
            do {
                let result = try await QQMusicAdditionalLogin.waitMusicApp(qr, onSubscribed: {
                    failures = 0
                    image = PlatformImage(data: qr.image)
                    status = scanned ? "已扫码，请在 QQ 音乐 App 中确认" : "等待使用 QQ 音乐 App 扫码"
                    statusIsError = false
                }, onScanned: {
                    scanned = true
                    status = "已扫码，请在 QQ 音乐 App 中确认"
                    statusIsError = false
                })
                try Task.checkCancellation()
                pending = nil
                await finish(credentials: result.credentials, nickname: result.nickname)
                return
            } catch is CancellationError {
                throw CancellationError()
            } catch let error where Self.isTransient(error) {
                failures += 1
                if failures >= Self.maxTransientFailures { throw error }
                try await Task.sleep(for: .seconds(2))
            } catch {
                pending = nil
                image = nil
                throw error
            }
        }
    }

    /// Connection-level failures (worth reconnecting) versus answers from the
    /// service such as expiry or cancellation (final).
    private static func isTransient(_ error: Error) -> Bool {
        if error is URLError { return true }
        if case ProviderRequestError.network = error { return true }
        // Gateway 5xx from Qishui (HTTP or business code) and its Passport
        // transport's connection failures are retryable, not final answers.
        if let qishui = error as? QishuiError, qishui.isTransientServerError { return true }
        if case QishuiPassportError.network = error { return true }
        let domain = (error as NSError).domain
        return domain == NSPOSIXErrorDomain || domain == NSURLErrorDomain
    }

    /// Picks up the pending QR when coming back from the official app.
    /// The login task restarts with the same code (see login()), so a scan
    /// confirmed while the app was backgrounded is never orphaned.
    private func resumeIfNeeded() {
        guard !isWaiting, pending != nil, !isSaving else { return }
        if case .qqMusic(let app) = pending, app.isExpired { pending = nil; image = nil }
        refresh = UUID()
    }

    /// Hint shown right under the QR: Tencent's login QRs (QQ and WeChat
    /// confirmed by real-device testing 2026-11-28) refuse recognition from
    /// a screenshot or the photo library, so the user needs a second device.
    private var singleDeviceHint: String? {
        switch provider {
        case .qq:
            switch qqChannel {
            case .wechat: return String(localized: "登录二维码不支持截图或从相册识别，请用另一台设备打开微信扫一扫直接扫码")
            case .qq: return String(localized: "登录二维码不支持截图或从相册识别，请用另一台设备打开 QQ 扫一扫直接扫码")
            case .qqmusic: return String(localized: "登录二维码不支持截图或从相册识别，请用另一台设备打开 QQ 音乐 App 扫一扫直接扫码")
            }
        case .kugou: return String(localized: "只有一台设备？截图二维码，到酷狗音乐 App 的扫一扫里从相册识别，然后回到这里。尚未确认是否支持相册识别，可能同时需要另一个设备用以登录")
        case .bodian: return String(localized: "只有一台设备？截图二维码，到波点音乐 App 的扫一扫里从相册识别，然后回到这里。尚未确认是否支持相册识别，可能同时需要另一个设备用以登录")
        default: return nil
        }
    }

    #if os(iOS)
    /// Keeps polling / the socket alive briefly while the user is in the official app.
    private func updateBackgroundTask(for phase: ScenePhase) {
        if phase == .background, pending != nil, backgroundTask == .invalid {
            backgroundTask = UIApplication.shared.beginBackgroundTask(withName: "Music account QR login") {
                endBackgroundTask()
            }
        } else if phase == .active {
            endBackgroundTask()
        }
    }

    private func endBackgroundTask() {
        guard backgroundTask != .invalid else { return }
        UIApplication.shared.endBackgroundTask(backgroundTask)
        backgroundTask = .invalid
    }
    #endif

    private func loginQishui() async throws {
        // Resume the pending code when one is still valid: qrCode() wipes
        // the old flow (cancelLogin) and mints a fresh code, which would
        // orphan a scan the user just confirmed in the Qishui app.
        let token: String
        if case .qishui(let savedToken, let scanURL) = pending, !qishuiAuth.isQRCodeExpired(token: savedToken) {
            token = savedToken
            if let decoded = Self.qrImage(scanURL) { image = decoded }
            status = "等待使用汽水音乐扫码"
            statusIsError = false
        } else {
            // Same stale-code guard as login(): hide the previous QR while
            // minting the new one.
            image = nil
            status = "正在获取二维码…"
            statusIsError = false
            loginStage = "取二维码"
            let qr = try await withTransientRetry { try await qishuiAuth.qrCode() }
            try Task.checkCancellation()
            guard let decoded = Self.qrImage(qr.scanURL.absoluteString) else { throw QishuiError.invalidResponse }
            image = decoded
            status = "等待使用汽水音乐扫码"
            statusIsError = false
            token = qr.token
            // Kept in pending so the background task starts for Qishui too
            // and a task restart resumes this code instead of a fresh one.
            pending = .qishui(token, qr.scanURL.absoluteString)
        }
        // Same transient tolerance as poll(): a network blip while the app
        // is backgrounded must not end the login with an error.
        loginStage = "等待扫码"
        var failures = 0
        while !Task.isCancelled {
            try await Task.sleep(for: .seconds(3))
            if qishuiAuth.isQRCodeExpired(token: token) { pending = nil; image = nil; status = "二维码已过期，请刷新"; statusIsError = true; return }
            let state: QishuiMusicAPI.QRStatus
            do {
                state = try await qishuiAuth.pollQRCode(token: token)
                failures = 0
            } catch is CancellationError {
                throw CancellationError()
            } catch let error where Self.isTransient(error) {
                failures += 1
                if failures >= Self.maxTransientFailures { throw error }
                continue
            } catch {
                // A final (non-transient) answer must not leave a dead code
                // in pending; same as waitQQMusic().
                pending = nil
                image = nil
                throw error
            }
            try Task.checkCancellation()
            switch state {
            case .waiting: status = "等待使用汽水音乐扫码"
            statusIsError = false
            case .scanned: status = "已扫码，请在汽水音乐中确认"
            statusIsError = false
            case .processing: status = "正在等待平台完成登录，请稍候…"
            statusIsError = false
            case .expired: pending = nil; image = nil; status = "二维码已过期，请刷新"; statusIsError = true; return
            case .confirmed(let credentials):
                pending = nil
                await finish(credentials: credentials, nickname: credentials["nickname"] ?? "汽水音乐用户")
                return
            }
        }
    }
    private func finish(credentials: [String: String], nickname: String) async {
        isSaving = true
        loginStage = "保存账号"
        defer { isSaving = false }
        do {
            // The scan is already confirmed; a save-step 502 retries saving
            // only, with the same credentials, never a rescan.
            try await withTransientRetry {
                if addsAccount {
                    let item = try await MusicAccountManager.shared.addAccount(provider: provider, credentials: credentials, nickname: nickname)
                    ToastCenter.shared.show(MusicAccountManager.shared.addedMessage(for: item))
                } else {
                    try await MusicAccountManager.shared.saveAndActivate(provider: provider, credentials: credentials, nickname: nickname)
                }
            }
            pendingSave = nil
            dismiss()
        } catch {
            pendingSave = (credentials, nickname)
            status = "保存账号失败：\(error.localizedDescription)（已确认的登录已保留，可重试保存，无需重新扫码）"
            statusIsError = true
        }
    }
    private static func qrImage(_ value: String) -> PlatformImage? {
        let filter = CIFilter.qrCodeGenerator()
        filter.message = Data(value.utf8)
        guard let output = filter.outputImage?.transformed(by: .init(scaleX: 8, y: 8)),
              let cg = CIContext().createCGImage(output, from: output.extent) else { return nil }
        #if os(macOS)
        return NSImage(cgImage: cg, size: NSSize(width: 200, height: 200))
        #else
        return UIImage(cgImage: cg)
        #endif
    }
}
#endif
