import SwiftUI

struct SettingsView: View {
    @EnvironmentObject private var settings: SettingsManager
    #if os(macOS)
    @StateObject private var accountsPresentation = MusicAccountsPresentation()
    #endif
    @Environment(\.openDestination) private var openDestination
    #if os(tvOS)
    @ObservedObject private var api = ImunServerAPI.shared
    #endif
    @StateObject private var storageModel = StorageSpaceModel()
    @State private var pendingStorageDeletion: StorageItem?
    @State private var automaticCacheLimitMB: Int?
    #if DEBUG
    @State private var showsOnboardingPreview = false
    #endif

    var body: some View {
        settingsForm
            .accessibilityIdentifier("settingsForm")
    }

    private var settingsForm: some View {
        Form {
            Group {
                // No imun account section: login, registration,
                // password change and logout live on the library
                // ("我的") page account panel. On TV the settings
                // tab still needs a way across to that panel, so
                // one account row routes there.
                #if os(tvOS)
                Section {
                    Button {
                        openDestination(.sidebar(.account))
                    } label: {
                        HStack {
                            Label("imun 账号", systemImage: "person.crop.circle")
                            Spacer()
                            Text(api.email ?? String(localized: "未登录"))
                                .foregroundStyle(.secondary)
                                .lineLimit(1)
                                .truncationMode(.middle)
                            DisclosureChevron()
                        }
                        .foregroundStyle(.primary)
                        .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .tvFocusLift()
                }
                #endif
                #if os(macOS)
                MusicAccountsSection(presentation: accountsPresentation)
                #endif
                #if DEBUG
                TemporarySettingsSection(showOnboarding: { showsOnboardingPreview = true })
                #endif
                #if os(macOS)

                AutoMixSettingsSection()
                #endif

                // No audio-source section: sources are managed
                // entirely in the server backend and synced after
                // login; the client only plays. There is deliberately
                // no source list or management entry anywhere in the
                // app (iOS and macOS share this form).

                // No audio section: sound effects and the equalizer
                // live in the player (waveform button / more menu),
                // where they can be auditioned against the song.

                #if os(iOS)
                Section("歌词") {
                    Picker("歌词样式", selection: $settings.lyricsStyle) {
                        ForEach(LyricsStyle.allCases) { style in
                            Text(style.displayName).tag(style)
                        }
                    }
                    .accessibilityIdentifier("lyricsStylePicker")
                }
                #endif

                #if os(macOS)
                Section("外观") {
                    Toggle("桌面歌词", isOn: $settings.showDesktopLyrics)
                    if settings.showDesktopLyrics {
                        Toggle("桌面歌词水平居中", isOn: $settings.desktopLyricsCentered)
                    }
                    Text("在屏幕上悬浮显示当前歌词，可拖动调整位置")
                        .font(Theme.Typography.caption)
                        .foregroundStyle(.secondary)
                }
                #endif

                // On iPhone the sheet's openDestination closes settings first.
                StorageSpaceSections(model: storageModel, pendingDeletion: $pendingStorageDeletion,
                                     automaticLimitMB: automaticCacheLimitMB) {
                    openDestination(.downloaded)
                }

                #if os(macOS)
                Section("通用") {
                    NavigationLink(value: Destination.shortcuts) {
                        Label("快捷键", systemImage: "keyboard")
                    }
                    .pageFormNavigationRow()
                }
                #endif

                // Sync is not macOS/NetEase-only: preferences and
                // playback handoff are platform-independent, and
                // the iOS handoff banner/list can never appear if
                // iOS has no way to enable sync. Gating on the
                // current provider also hid the toggle (and the
                // error/reconnect row) from anyone who switched
                // provider while sync was on, leaving it running
                // with no way to turn it off.
                SyncSettingsSection()

                AboutSections()
            }
            .pageFormRows()
        }
        .pageFormStyle()
        // TV: cap the form so labels and toggles stay in one
        // reading column instead of spanning the whole panel.
        .tvContentWidth(1150)
        // Sheet-hosted settings must not inherit a chromatic tint:
        // toggles and pickers stay ink like the rest of the chrome.
        .tint(Theme.accent)
        .nativeTabBarScrolling()
        // Host presentations on the Form, never on a Section: iOS dismisses them when the List re-renders.
        #if os(macOS)
        .modifier(MusicAccountsPresenter(presentation: accountsPresentation))
        #endif
        .storageSpaceHost(model: storageModel, pendingDeletion: $pendingStorageDeletion,
                          automaticLimitMB: $automaticCacheLimitMB)
        #if DEBUG
        .sheet(isPresented: $showsOnboardingPreview) {
            // Preview: never changes the accepted disclaimer version or completion state.
            OnboardingView(onDeclineDisclaimer: { showsOnboardingPreview = false },
                           onFinish: { showsOnboardingPreview = false })
        }
        #endif
    }

}
