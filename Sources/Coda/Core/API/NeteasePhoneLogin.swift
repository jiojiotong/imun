#if os(macOS)
import Foundation

/// Phone-number login on an isolated client, for adding an account without
/// touching the active session. Mirrors the shared-client
/// `sendSMSCode` / `loginCellphone` in NeteaseAPI, and follows the same
/// pattern as `qrKey(using:)` / `qrCheck(using:)`: no
/// `MusicProviderContext.requireNetease()` check, so adding a NetEase
/// account works even when another platform is currently selected.
extension NeteaseAPI {
    /// Sends an SMS verification code for phone-number login
    /// (upstream: `/api/sms/captcha/sent`).
    static func sendSMSCode(phone: String, countryCode: String = "86", using isolated: NeteaseClient) async throws {
        let data = try await isolated.api("/sms/captcha/sent",
                                          ["ctcode": countryCode, "cellphone": phone,
                                           "secrete": "music_middleuser_pclogin"])
        _ = try isolated.decoded(CodeOnly.self, from: data)
    }

    /// Phone-number login with an SMS code (upstream: `/api/w/login/cellphone`).
    /// Auth cookies arrive via Set-Cookie and land in `isolated`.
    static func loginCellphone(phone: String, captcha: String, countryCode: String = "86", using isolated: NeteaseClient) async throws {
        let data = try await isolated.api("/w/login/cellphone",
                                          ["type": "1", "https": "true",
                                           "phone": phone, "countrycode": countryCode,
                                           "captcha": captcha, "remember": "true"])
        _ = try isolated.decoded(CodeOnly.self, from: data)
        guard isolated.isLoggedIn else {
            throw NeteaseAPIError.business(code: -1, message: String(localized: "登录失败，请重试"))
        }
    }
}
#endif
