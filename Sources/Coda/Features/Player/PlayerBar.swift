import SwiftUI

/// Window-owned chrome delegates all content and sizing to the shared dock.
#if os(macOS)
struct PlayerBar: View {
    var body: some View {
        DockedPlayerBar()
            .modifier(DesktopFloatingSurface())
            .modifier(NowPlayingZoomSourceReporter(cornerRadius: 26))
            .padding(.horizontal, Theme.Layout.playerBarHorizontalMargin)
            .padding(.bottom, Theme.Layout.playerBarBottomMargin)
    }
}

#endif

/// One row on Mac and iPad, fitted to the space remaining beside the sidebar.
private struct DockedPlayerBar: View {
    @EnvironmentObject private var player: PlayerService
    @EnvironmentObject private var account: AccountStore
    @EnvironmentObject private var settings: SettingsManager

    #if os(tvOS)
    @Namespace private var dockFocus
    #endif

    var body: some View {
        GeometryReader { proxy in
            let showsProgress = proxy.size.width >= Theme.Layout.playerBarProgressMinimumWidth
            HStack(spacing: Theme.Spacing.component) {
                trackSummary
                    .frame(maxWidth: showsProgress ? 180 : .infinity, alignment: .leading)
                if showsProgress {
                    ScrubberLane()
                        .frame(minWidth: 140, maxWidth: .infinity)
                        .disabled(!player.hasCurrentTrack)
                        .opacity(player.hasCurrentTrack ? 1 : 0.4)
                }
                controls(showsPanelControls: proxy.size.width >= 640)
                    .fixedSize(horizontal: true, vertical: false)
            }
            .padding(.horizontal, 16)
            .frame(width: proxy.size.width, height: dockHeight)
        }
        .frame(height: dockHeight)
        .accessibilityElement(children: .contain)
        #if os(tvOS)
        // Remote: Play/Pause works while focus is in the dock, and
        // Menu first closes a side panel opened from the dock menu
        // instead of leaving the page. The dock is its own focus
        // section whose default stop is the play button, so moving
        // down into it never lands on the artwork/title stop.
        .focusSection()
        .focusScope(dockFocus)
        .onPlayPauseCommand { player.togglePlayPause() }
        .onExitCommand {
            if player.activePanel != nil { player.activePanel = nil }
        }
        #endif
    }

    private var dockHeight: CGFloat {
        #if os(tvOS)
        // 10-foot dock: 64pt with 44pt stops is iPad-sized.
        return 80
        #else
        return Theme.Layout.playerBarHeight
        #endif
    }

    private var dockButtonSide: CGFloat {
        #if os(tvOS)
        return 56
        #else
        return 44
        #endif
    }

    private var trackSummary: some View {
        Button {
            guard player.hasCurrentTrack else { return }
            #if os(iOS) || os(tvOS)
            if #available(iOS 18.0, *) {
                player.showNowPlaying = true
            } else {
                withAnimation(AppAnimation.smooth) { player.showNowPlaying = true }
            }
            #else
            withAnimation(AppAnimation.smooth) { player.showNowPlaying = true }
            #endif
        } label: {
            HStack(spacing: Theme.Spacing.control) {
                CachedAsyncImage(url: player.currentTrack?.album.picUrl?.resizedImageURL(256))
                    .modifier(PlayerArtworkFrame(size: {
                        #if os(tvOS)
                        return CGFloat(56)
                        #else
                        return CGFloat(40)
                        #endif
                    }(), style: .dock))
                VStack(alignment: .leading, spacing: 3) {
                    Text(player.currentTrack?.name ?? String(localized: "未在播放"))
                        .font(Theme.Typography.trackTitle)
                        #if !os(tvOS)
                        .frame(height: 18)
                        #endif
                        .foregroundStyle(.primary)
                        .lineLimit(1)
                    Text(player.currentTrack?.artistNames ?? "imun")
                        .font(Theme.Typography.secondary)
                        #if !os(tvOS)
                        .frame(height: 16)
                        #endif
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                }
                .dynamicTypeSize(.xSmall ... .large)
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .tvFocusLift()
        .disabled(!player.hasCurrentTrack)
        .accessibilityHint(player.hasCurrentTrack ? "打开完整播放器" : "暂无正在播放的歌曲")
        .accessibilityIdentifier("iPadOpenNowPlaying")
    }

    private func controls(showsPanelControls: Bool) -> some View {
        HStack(spacing: 0) {
            favoriteButton
            PlayerTransportButton(icon: "backward.fill", label: "上一首", size: dockGlyphSize,
                                  width: dockButtonSide, tint: .primary, height: dockButtonSide,
                                  disabled: player.isFMMode, action: player.previous)
            PlayerPlayPauseButton(isPlaying: player.isPlaying, isLoading: player.showsPlaybackLoading,
                                  size: dockPlayGlyphSize, width: dockButtonSide, tint: .primary, height: dockButtonSide,
                                  action: player.togglePlayPause)
                .accessibilityIdentifier("iPadPlayPauseButton")
                #if os(tvOS)
                .prefersDefaultFocus(true, in: dockFocus)
                #endif
            PlayerTransportButton(icon: "forward.fill", label: "下一首", size: dockGlyphSize,
                                  width: dockButtonSide, tint: .primary, height: dockButtonSide, action: player.next)
            CurrentPlaybackDeviceButton(showsName: false, tint: .primary)
            #if os(macOS)
            VolumeControl(controlWidth: 44)
            if showsPanelControls {
                PlayerTransportButton(icon: "quote.bubble", label: "歌词", size: 19,
                                      width: 44, tint: .primary, height: 44,
                                      active: player.activePanel == .lyrics, isToggle: true) {
                    player.activePanel = player.activePanel == .lyrics ? nil : .lyrics
                }
                PlayerTransportButton(icon: "inset.filled.bottomthird.square", label: "桌面歌词", size: 19,
                                      width: 44, tint: .primary, height: 44,
                                      active: settings.showDesktopLyrics, isToggle: true) {
                    settings.showDesktopLyrics.toggle()
                }
                PlayerTransportButton(icon: "list.bullet", label: "播放列表", size: 19,
                                      width: 44, tint: .primary, height: 44,
                                      active: player.activePanel == .queue, disabled: player.isFMMode,
                                      isToggle: true) {
                    player.activePanel = player.activePanel == .queue ? nil : .queue
                }
            }
            #endif
            if let track = player.currentTrack {
                NowPlayingTrackMoreMenu(track: track, tint: .primary,
                                        accessibilityID: "iPadDockMoreMenu", showsLyricsAdjustment: false,
                                        showsPlaybackControls: true, showsPlaybackPanels: !showsPanelControls,
                                        buttonWidth: dockButtonSide)
            } else {
                Image(systemName: "ellipsis")
                    .font(.system(size: 22, weight: .medium))
                    .frame(width: 44, height: 44)
                    .accessibilityHidden(true)
            }
        }
        .disabled(!player.hasCurrentTrack)
        .opacity(player.hasCurrentTrack ? 1 : 0.4)
    }

    private var dockGlyphSize: CGFloat {
        #if os(tvOS)
        return 30
        #else
        return 24
        #endif
    }

    private var dockPlayGlyphSize: CGFloat {
        #if os(tvOS)
        return 34
        #else
        return 26
        #endif
    }

    private var favoriteButton: some View {
        #if os(tvOS)
        PlayerFavoriteButton(trackID: player.currentTrack?.id, size: 28, side: dockButtonSide)
        #else
        PlayerFavoriteButton(trackID: player.currentTrack?.id, size: 22, side: dockButtonSide)
        #endif
    }
}

// MARK: - Icon button
#if os(macOS)

/// How the one queue-order control presents each state. Here rather than on
/// the enum itself so `QueueOrder` stays a pure Core type: three transports
/// (this bar, the now-playing page, the Dock menu) read the same two answers.
extension QueueOrder {
    /// `wand.and.stars` for AutoMix: it reads as "smart shuffle" next to the
    /// plain `shuffle` arrows, and the accent tint the button applies to any
    /// non-listed state carries the rest.
    var symbolName: String {
        switch self {
        case .listed, .shuffled: return "shuffle"
        case .autoMix: return "wand.and.stars"
        }
    }

    /// Tooltip / menu wording for the state the control is *in*.
    var controlHelp: LocalizedStringKey {
        switch self {
        case .listed, .shuffled: return "随机播放"
        case .autoMix: return "AutoMix 顺序"
        }
    }

    /// The Dock menu names all three states — it is a list of them rather than
    /// a button standing in one, so `listed` gets a word of its own.
    var menuTitle: String {
        switch self {
        case .listed: return String(localized: "列表顺序")
        case .shuffled: return String(localized: "随机播放")
        case .autoMix: return String(localized: "AutoMix 顺序")
        }
    }
}
#endif

struct PlayerIconButton: View {
    let icon: String
    var size: CGFloat = 14
    var isActive = false
    var disabled = false
    let action: () -> Void

    @State private var isHovering = false
    @Environment(\.colorScheme) private var colorScheme

    var body: some View {
        Button(action: action) {
            Group {
                if icon == "heart" || icon == "heart.fill" {
                    PlayerHeartIcon(liked: icon == "heart.fill", size: size)
                } else {
                    Image(systemName: icon)
                        .modifier(PlayerSymbolTransition(symbol: icon))
                        .font(.system(size: size, weight: .medium))
                        .foregroundStyle(isActive ? AnyShapeStyle(Theme.accent) : AnyShapeStyle(.primary))
                }
            }
                .frame(width: 26, height: 26)
                .background(
                    RoundedRectangle(cornerRadius: 7, style: .continuous)
                        .fill(backgroundColor)
                )
                .contentShape(Rectangle())
        }
        .buttonStyle(.pressable)
        .tvFocusLift()
        .disabled(disabled)
        .opacity(disabled ? 0.35 : 1)
        #if !os(tvOS)
        .onHover { isHovering = $0 }
        #endif
        .animation(AppAnimation.quick, value: isHovering)
    }

    private var backgroundColor: Color {
        let base: Color = colorScheme == .dark ? .white : .black
        if isHovering, !disabled { return base.opacity(0.08) }
        if isActive { return base.opacity(0.12) }
        return .clear
    }
}

/// Shared favorite glyph for song rows, the full player and playback controls.
struct PlayerHeartIcon: View {
    let liked: Bool
    var size: CGFloat = 22
    var tint: Color = .primary
    var feedbackTrigger = 0
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var body: some View {
        ZStack {
            Image(systemName: "heart")
                .opacity(liked ? 0 : 1)
            Image(systemName: "heart.fill")
                .foregroundStyle(tint)
                .opacity(liked ? 1 : 0)
        }
        .font(.system(size: size, weight: .regular))
        .foregroundStyle(tint)
        .animation(reduceMotion ? nil : .easeInOut(duration: 0.18), value: liked)
        .modifier(PlayerSymbolBounce(trigger: feedbackTrigger))
        .accessibilityHidden(true)
    }
}

/// Keep animation identity with the song; optimistic state changes only fade.
/// A single bounce confirms a completed favorite request from this button.
struct PlayerFavoriteButton: View {
    let trackID: Int?
    var size: CGFloat = 22
    var side: CGFloat = 44
    var tint: Color = .primary

    var body: some View {
        PlayerFavoriteButtonBody(trackID: trackID, size: size, side: side, tint: tint)
            .id(trackID)
    }
}

private struct PlayerFavoriteButtonBody: View {
    let trackID: Int?
    let size: CGFloat
    let side: CGFloat
    let tint: Color
    @EnvironmentObject private var account: AccountStore
    @Environment(\.openLogin) private var openLogin
    @State private var feedbackTrigger = 0
    @State private var isUpdating = false

    var body: some View {
        let liked = trackID.map { account.isLiked($0) } ?? false
        Button {
            guard let trackID, !isUpdating else { return }
            if ImunServerAPI.isConfigured && !ImunServerAPI.shared.isLoggedIn { openLogin(); return }
            let session = account.sessionRevision
            isUpdating = true
            Task { @MainActor in
                defer { isUpdating = false }
                await account.toggleLike(trackID: trackID)
                if !liked, account.sessionRevision == session, account.isLiked(trackID) {
                    feedbackTrigger += 1
                }
            }
        } label: {
            PlayerHeartIcon(liked: liked, size: size, tint: tint, feedbackTrigger: feedbackTrigger)
                .frame(width: side, height: side)
                .contentShape(Rectangle())
        }
        .buttonStyle(.pressable)
        .tvFocusLift()
        .disabled(isUpdating || trackID == nil || (!ImunServerAPI.isConfigured && !account.provider.supportsFavoriteChanges))
        .accessibilityLabel(liked ? "取消喜欢" : "喜欢")
        .accessibilityValue(liked ? "已喜欢" : "未喜欢")
        #if !os(tvOS)
        .help(liked ? String(localized: "取消喜欢") : String(localized: "喜欢"))
        #endif
    }
}

// MARK: - Like button

struct LikeButton: View {
    let trackID: Int
    var size: CGFloat = 13
    var side: CGFloat = 26

    var body: some View {
        PlayerFavoriteButton(trackID: trackID, size: size, side: side)
    }
}

// MARK: - Scrubber

/// Reuse the detail player's rail, time layout and seek handling on the dock.
struct ScrubberLane: View {
    var body: some View {
        NowPlayingScrubber(showsRemainingTime: true, tint: .primary, showsQualityControl: false, alignsWithTrackSummary: true)
            .frame(maxWidth: 460)
    }
}

/// The system-volume adapter supplies its observed level on iOS.
struct PlayerVolumeIcon: View {
    let volume: Double
    var size: CGFloat = 15

    private var symbol: String {
        switch volume {
        case ...0.001: return "speaker.slash.fill"
        case ..<0.35: return "speaker.wave.1.fill"
        case ..<0.7: return "speaker.wave.2.fill"
        default: return "speaker.wave.3.fill"
        }
    }

    var body: some View {
        Image(systemName: symbol)
            .font(.system(size: size))
            .modifier(PlayerSymbolTransition(symbol: symbol))
            .frame(width: 22)
            .accessibilityHidden(true)
    }
}

// MARK: - Volume

struct VolumeControl: View {
    var controlWidth: CGFloat = 26
    @EnvironmentObject private var player: PlayerService
    @State private var showPopover = false

    var body: some View {
        Group {
            if controlWidth == 44 {
                PlayerTransportButton(icon: volumeIcon, label: "音量", size: 19,
                                      width: 44, tint: .primary, height: 44) {
                    showPopover.toggle()
                }
            } else {
                PlayerIconButton(icon: volumeIcon, size: 13) { showPopover.toggle() }
            }
        }
        #if os(tvOS)
        // Popovers are unavailable on tvOS; present as a sheet instead.
        .sheet(isPresented: $showPopover) { volumeContent }
        #else
        .popover(isPresented: $showPopover, arrowEdge: .top) { volumeContent }
        #endif
        #if !os(tvOS)
        .help("音量")
        #endif
    }

    @ViewBuilder
    private var volumeContent: some View {
        #if os(tvOS)
        // The vertical drag slider has no remote equivalent;
        // step buttons adjust the same player volume.
        TVStepControl(
                value: Binding(get: { Double(player.volume) },
                               set: { player.volume = Float($0) }),
                range: 0...1,
                step: 0.1,
                accessibilityLabelText: String(localized: "音量"),
                valueText: "\(Int((player.volume * 100).rounded()))%")
        .frame(width: 320)
        .padding(16)
        #else
        VolumeSlider()
            .padding(.vertical, 12)
            .padding(.horizontal, 10)
        #endif
    }

    private var volumeIcon: String {
        switch player.volume {
        case 0: return "speaker.slash"
        case ..<0.4: return "speaker.wave.1"
        case ..<0.75: return "speaker.wave.2"
        default: return "speaker.wave.3"
        }
    }
}

struct VolumeSlider: View {
    @EnvironmentObject private var player: PlayerService

    var body: some View {
        PlayerSlider(
            fraction: Double(player.volume), axis: .vertical, fillColor: .primary,
            trackColor: .primary.opacity(NowPlayingSliderStyle.trackOpacity),
            onChanged: { player.volume = Float($0) },
            onEnded: { player.volume = Float($0) },
            accessibilityLabelText: String(localized: "音量"),
            accessibilityStep: 0.1
        )
        .frame(width: 22, height: 110)
    }

}

#if os(iOS) || os(tvOS)
/// Align the window-owned dock with the detail column without making the
/// navigation hierarchy observe every split-view geometry update.
struct IPadMainColumnPlayerBar: View {
    @ObservedObject var geometry: MainColumnGeometry

    var body: some View {
        Group {
            // A zero-width proposal still lets the fixed-size transport
            // buttons draw outside the window during the first scene layout.
            if geometry.layout.width > 0 {
                IPadDockedPlayerBar()
                    // Preserve artwork and native controls across rotation;
                    // changing identity on every width update flashes the dock.
                    .transaction { $0.animation = nil }
                    .padding(.horizontal, Theme.Layout.iPadPlayerBarHorizontalMargin)
                    .padding(.bottom, Theme.Layout.iPadPlayerBarBottomMargin)
                    .frame(width: geometry.layout.width)
                    .frame(maxWidth: .infinity, alignment: .trailing)
            }
        }
    }
}

/// Same shape and contrast rules on supported iPadOS versions; the OS only
/// changes the material implementation.
struct IPadFloatingSurface: ViewModifier {
    func body(content: Content) -> some View {
        let shape = RoundedRectangle(cornerRadius: Theme.Layout.iPadChromeCornerRadius, style: .continuous)
        // Sidebar, back button and dock all float over the page.
        content
            .blocksTouchPassThrough(in: shape)
            .modifier(FloatingGlassSurface(shape: shape))
    }
}

/// A floating playback surface shared by all iPad destinations.
struct IPadDockedPlayerBar: View {
    @Environment(\.nowPlayingTransitionNamespace) private var transitionNamespace

    var body: some View {
        DockedPlayerBar()
            .modifier(IPadFloatingSurface())
            .nowPlayingTransitionSource(in: transitionNamespace)
            .accessibilityIdentifier("iPadPlayerDock")
    }
}

#endif

/// One transport row for iPhone and iPad, in either orientation.
struct PlayerTransportControls: View {
    @EnvironmentObject private var player: PlayerService
    let width: CGFloat
    var height: CGFloat = 64
    /// The split player lets glyphs grow with its cover.
    var maxGlyphScale: CGFloat = 1
    /// Full player only: the remote's first stop is Play/Pause,
    /// not the artwork or a lyric line.
    var prefersDefaultFocus = false
    @FocusState private var playButtonFocused: Bool

    private var glyphScale: CGFloat { min(max(0.5, maxGlyphScale), max(0.5, width / 280)) }

    private var orderIcon: String {
        #if os(macOS)
        player.queueOrder.symbolName
        #else
        "shuffle"
        #endif
    }

    private var orderLabel: String {
        #if os(macOS)
        switch player.queueOrder {
        case .listed: return "顺序播放"
        case .shuffled: return "随机播放"
        case .autoMix: return "智能混音顺序"
        }
        #else
        return "随机播放"
        #endif
    }

    private var orderActive: Bool {
        #if os(macOS)
        player.queueOrder != .listed
        #else
        player.shuffleEnabled
        #endif
    }

    private func cycleOrder() {
        #if os(macOS)
        player.cycleQueueOrder()
        #else
        player.toggleShuffle()
        #endif
    }

    /// tvOS has no hover tooltip and the loop glyphs alone do not
    /// say which of the four modes is current, so the button carries
    /// the mode name as a small caption under the glyph.
    private var loopCaption: String? {
        #if os(tvOS)
        return player.loopMode.title
        #else
        return nil
        #endif
    }

    var body: some View {
        HStack(spacing: 0) {
            #if os(iOS) || os(tvOS)
            if player.isFMMode {
                PlayerTransportButton(
                    icon: "trash",
                    label: "不喜欢",
                    size: 17 * glyphScale, width: width / 5, height: height
                ) {
                    player.fmTrash()
                }
            } else {
                SleepTimerTransportButton(player: player,
                                          size: 17 * glyphScale, width: width / 5, height: height)
            }
            #else
            PlayerTransportButton(
                icon: player.isFMMode ? "trash" : orderIcon,
                label: player.isFMMode ? "不喜欢" : orderLabel,
                size: 17 * glyphScale, width: width / 5, height: height,
                active: !player.isFMMode && orderActive,
                isToggle: !player.isFMMode
            ) {
                if player.isFMMode { player.fmTrash() } else { cycleOrder() }
            }
            #endif
            PlayerTransportButton(icon: "backward.fill", label: "上一首", size: 28 * glyphScale,
                                  width: width / 5, height: height, disabled: player.isFMMode, action: player.previous)
            PlayerPlayPauseButton(isPlaying: player.isPlaying, isLoading: player.showsPlaybackLoading,
                                  size: 40 * glyphScale, width: width / 5, height: height,
                                  action: player.togglePlayPause)
                .accessibilityIdentifier("iPadPlayPauseButton")
                #if os(tvOS)
                .focused($playButtonFocused)
                #endif
            PlayerTransportButton(icon: "forward.fill", label: "下一首", size: 28 * glyphScale,
                                  width: width / 5, height: height, action: player.next)
            #if os(iOS) || os(tvOS)
            PlayerTransportButton(icon: player.loopMode.icon,
                                  label: player.loopMode.title, size: 17 * glyphScale, width: width / 5, height: height,
                                  active: player.repeatMode != .off || player.shuffleEnabled, disabled: player.isFMMode,
                                  isToggle: true, caption: loopCaption, action: player.cycleLoopMode)
            #else
            PlayerTransportButton(icon: player.repeatMode == .one ? "repeat.1" : "repeat",
                                  label: "循环模式", size: 17 * glyphScale, width: width / 5, height: height,
                                  active: player.repeatMode != .off, disabled: player.isFMMode,
                                  isToggle: true, action: player.cycleRepeatMode)
            #endif
        }
        #if os(tvOS)
        .onAppear {
            // Only the full player opts in; the dock must not steal
            // focus from browsing when it appears at launch.
            if prefersDefaultFocus { playButtonFocused = true }
        }
        #endif
    }
}

enum PlayerControlAppearance {
    static let tint: Color = Theme.PlayerChrome.ink()
    static let barTint: Color = .primary
}

/// Shared transport appearance for full and docked playback controls.
struct PlayerTransportButton: View {
    let icon: String
    let label: String
    var size: CGFloat = 28
    let width: CGFloat
    var tint: Color = PlayerControlAppearance.tint
    var height: CGFloat = 64
    var active = false
    var disabled = false
    /// Toggle-like buttons announce 已开启/已关闭; momentary ones
    /// (previous/next/trash) must not claim a state they do not have.
    var isToggle = false
    /// Small text under the glyph (tvOS loop mode). The accessibility
    /// label already carries the same words, so it is hidden there.
    var caption: String? = nil
    let action: () -> Void
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var body: some View {
        Button(action: action) {
            VStack(spacing: 2) {
                Image(systemName: icon)
                    .modifier(PlayerSymbolTransition(symbol: icon))
                    .font(.system(size: size, weight: .semibold))
                if let caption {
                    Text(caption)
                        .font(.system(size: 15, weight: .semibold))
                        .lineLimit(1)
                        .accessibilityHidden(true)
                }
            }
            .foregroundStyle(tint)
            .frame(width: width, height: height)
            .background {
                RoundedRectangle(cornerRadius: 8)
                    .fill(tint.opacity(active ? 0.14 : 0))
                    .frame(width: min(width, caption == nil ? size + 16 : max(size + 16, 88)),
                           height: min(height, caption == nil ? size + 12 : size + 36))
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(PlayerTransportButtonStyle(diameter: min(width, height, size + 16), tint: tint))
        .tvFocusLift()
        .animation(reduceMotion ? nil : .easeInOut(duration: 0.2), value: active)
        .disabled(disabled)
        .opacity(disabled ? 0.35 : 1)
        .accessibilityLabel(Text(label))
        .accessibilityValue(isToggle ? (active ? "已开启" : "已关闭") : "")
    }
}

struct PlayerPlayPauseButton: View {
    let isPlaying: Bool
    let isLoading: Bool
    var size: CGFloat = 40
    let width: CGFloat
    var tint: Color = PlayerControlAppearance.tint
    var height: CGFloat = 64
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            ZStack {
                if isLoading {
                    ProgressView().tint(tint)
                } else {
                    Image(systemName: isPlaying ? "pause.fill" : "play.fill")
                        .font(.system(size: size, weight: .semibold))
                        .modifier(PlayerSymbolTransition(symbol: isPlaying ? "pause.fill" : "play.fill"))
                }
            }
            .frame(width: width, height: height)
            .contentShape(Rectangle())
            .foregroundStyle(tint)
        }
        .buttonStyle(PlayerTransportButtonStyle(diameter: min(width, height, size + 16), tint: tint))
        .tvFocusLift()
        // The spinner must not hide that tapping still pauses:
        // loading replaces the pause glyph, not the action.
        .accessibilityLabel(isLoading
            ? (isPlaying ? "正在加载，点按暂停" : "正在加载")
            : (isPlaying ? "暂停" : "播放"))
    }
}
