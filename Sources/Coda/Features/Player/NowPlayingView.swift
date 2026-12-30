import SwiftUI
import AVFAudio

#if os(iOS) || os(tvOS)
// SPDX-License-Identifier: GPL-3.0-only
// Motion adapted from youshen2/MeloX at 09713edb847a0f0a3515a34f779cc630d4fe5985:
// NowPlayingMotionSpec.swift and the shared overlay in NowPlayingView.swift.
// See ThirdPartyNotices/MeloX.md for iOS 16 and renderer adaptations.
private enum PortraitPageMotion {
    static func artwork(reduced: Bool) -> Animation? {
        guard !reduced else { return nil }
        return smooth(duration: 0.30)
    }

    static func lyricsSpatial(reduced: Bool) -> Animation? {
        guard !reduced else { return nil }
        return .interpolatingSpring(mass: 1, stiffness: 350, damping: 40, initialVelocity: 0)
    }

    static func opacity(reduced: Bool) -> Animation? {
        reduced ? nil : .timingCurve(0.42, 0, 0.58, 1, duration: 0.18)
    }

    static func header(presented: Bool, reduced: Bool) -> Animation? {
        guard !reduced else { return nil }
        return smooth(duration: presented ? 0.40 : 0.24).delay(presented ? 0.08 : 0)
    }

    static func smooth(duration: Double) -> Animation {
        if #available(iOS 17, tvOS 17, *) { return .smooth(duration: duration) }
        // No-bounce spring fallback for the physical iPad on iPadOS 16.
        return .spring(response: duration, dampingFraction: 1)
    }
}
#endif

#if os(iOS)
final class SystemVolume: ObservableObject {
    @Published private(set) var fraction = Double(AVAudioSession.sharedInstance().outputVolume)

    private var observation: NSKeyValueObservation?

    init() {
        observation = AVAudioSession.sharedInstance().observe(\.outputVolume, options: [.initial, .new]) {
            [weak self] _, _ in
            DispatchQueue.main.async { [weak self] in
                self?.fraction = Double(AVAudioSession.sharedInstance().outputVolume)
            }
        }
    }
}
#endif

#if os(tvOS)
/// tvOS has no readable system output volume; the TV owns it.
final class SystemVolume: ObservableObject {
    @Published private(set) var fraction = 1.0
}
#endif

/// Immersive full-window now-playing page: artwork-driven flowing backdrop,
/// large artwork on the left, big synced lyrics on the right.
struct NowPlayingView: View {
    let onOpenDestination: (Destination) -> Void
    let backgroundColorScheme: ColorScheme

    @EnvironmentObject private var player: PlayerService
    @EnvironmentObject private var account: AccountStore
    @EnvironmentObject private var settings: SettingsManager
    #if os(macOS)
    @EnvironmentObject private var artworkStore: NowPlayingArtworkStore
    #endif
    #if os(iOS) || os(tvOS)
    @Environment(\.nowPlayingBackgroundIsExternal) private var backgroundIsExternal
    @Environment(\.dismissNowPlayingAction) private var dismissNowPlayingAction
    @Environment(\.dismissNowPlayingThenAction) private var dismissNowPlayingThenAction
    #endif

    @Environment(\.accessibilityReduceMotion) private var reducePlayerMotion
    @ScaledMetric(relativeTo: .title3) private var iPadMetadataHeight: CGFloat = 56
    #if os(iOS) || os(tvOS)
    // Restore the last explicit lyric/artwork choice across presentations and launches.
    @AppStorage("player.singleColumnLyricsVisible") private var showsSingleColumnLyrics = true
    @ObservedObject private var equalizer = EqualizerSettings.shared
    @ObservedObject private var soundEffects = SoundEffectSettings.shared
    @State private var showsAudioEffects = false
    @State private var audioEffectsInitialTab: AudioEffectsTab = .effects
    @State private var loadedArtwork = CachedImageState()
    @State private var loadedArtworkColors: ArtworkColors = .fallback
    @State private var portraitLyricsEntrancePresented = true
    @State private var portraitLyricsEntranceStartedAt: ContinuousClock.Instant?
    @State private var portraitLyricsExitStartedAt: ContinuousClock.Instant?
    @State private var portraitPreparedLyricsTrackID: Int?
    @State private var portraitArtworkPageFrame: CGRect = .zero
    @State private var portraitMetadataTop: CGFloat = 0
    #if os(iOS) || os(tvOS)
    @StateObject private var systemVolume = SystemVolume()
    #endif
    @State private var portraitControlsCollapsed = false
    @State private var portraitControlsHeight: CGFloat = 320
    @State private var portraitControlsActivityGeneration = 0
    @State private var portraitControlsInteractionActive = false
    /// The page kept behind the large artwork. Closing a panel to the artwork
    /// keeps that panel until its exit finishes; only then do the lyrics load
    /// behind the artwork, so no switch ever passes through them.
    @State private var portraitPageBehindArtwork: NowPlayingContentPage = .lyrics
    /// The artwork state before the current update; onChange refreshes it
    /// after the render, so a switch away from the artwork still reads true.
    @State private var portraitArtworkWasShown = false
    @Environment(\.accessibilityVoiceOverEnabled) private var playerVoiceOverEnabled
    #endif
    @State private var showLyricsOnMobile = false
    private enum IPadPanel { case lyrics, queue, comments }
    @State private var iPadPanel: IPadPanel = .lyrics
    @State private var iPadComments: SongCommentsStore?
    @State private var playlistTrack: Track?
    /// Upward displacement of the whole player page while a swipe-up gesture
    /// follows the finger (0 = resting at the current track).
    @State private var pageDragOffset: CGFloat = 0
    /// The in-flight drag claimed the page (vertical-dominant at
    /// claim time); it keeps following the finger until it ends.
    @State private var pageSwipeClaimed = false
    @State private var isCompletingPageSwipe = false
    /// A swipe that lands while the previous page is still sliding out is
    /// queued, not dropped: fast repeated swipes each advance one track.
    @State private var pendingPageSwipeCount = 0
    @State private var pageSwipeGeneration = 0
    /// While a page swipe is in flight (and briefly after it
    /// lifts), button actions on the page are swallowed: the
    /// page follows the finger, so the button under the
    /// touch-down never sees the finger leave and would fire
    /// on release -- a swipe starting on the lyric capsule or
    /// the lyrics toggle used to land on the lyrics page.
    @State private var suppressPageTapUntil = Date.distantPast
    private var pageTapSuppressed: Bool { Date() < suppressPageTapUntil }
    @Environment(\.scenePhase) private var scenePhase
    /// The full-page swipe-up pager is only active on the phone artwork page:
    /// lyrics and queue panels scroll, and other layouts have no next page.
    private func allowsUpNextPageSwipe(size: CGSize) -> Bool {
        // tvOS: no touch surface swipe pager; next/previous are the
        // focusable transport buttons and Menu is back.
        #if os(iOS)
        UIDevice.current.userInterfaceIdiom == .phone
            && usesPortraitLayout(size: size)
            && portraitShowsArtwork
        #else
        false
        #endif
    }

    var body: some View {
        GeometryReader { geo in
            let pageHeight = max(geo.size.height, 1)
            let pageSwipeAllowed = allowsUpNextPageSwipe(size: geo.size)
            ZStack(alignment: .top) {
                #if os(iOS) || os(tvOS)
                if pageDragOffset > 0 {
                    Group {
                        if let nextTrack = player.upNextTrackPreview {
                            NowPlayingUpNextPage(track: nextTrack, width: geo.size.width, height: pageHeight).equatable()
                        } else {
                            NowPlayingUpNextLoadingPage(width: geo.size.width, height: pageHeight)
                        }
                    }
                    .frame(width: geo.size.width, height: pageHeight)
                    .offset(y: pageHeight - pageDragOffset)
                    .allowsHitTesting(false)
                    .accessibilityHidden(true)
                }
                #endif
                ZStack {
                    #if os(iOS) || os(tvOS)
                    if !backgroundIsExternal { backdrop }
                    #else
                    backdrop
                    #endif

                    #if os(iOS) || os(tvOS)
                    if usesPortraitLayout(size: geo.size) {
                        portraitLayout(size: geo.size)
                    } else {
                        regularLayout(size: geo.size)
                    }
                    #else
                    if geo.size.width < WindowLayout.singleColumnPlayerWidth {
                        compactLayout(size: geo.size)
                    } else {
                        regularLayout(size: geo.size)
                    }
                    #endif
                }
                // Pin to the screen width so an intrinsically-wide child can never
                // stretch the ZStack and push the corner overlays off-screen.
                .frame(width: geo.size.width)
                .environment(\.playlistPanelSelected, playlistTrack != nil)
                #if os(macOS)
                .overlay(alignment: .top) {
                    DesktopPlayerHandle(close: close)
                        .padding(.top, NowPlayingSplitGeometry.verticalInset(height: geo.size.height))
                }
                #endif
                .offset(y: -pageDragOffset)
                // Once the swipe claims the page, nothing on it
                // may take the touch: buttons keep tracking a
                // finger that never leaves their (moving) bounds
                // and fire on release, and the scrubber would
                // seek on the swipe's sideways drift. The drag
                // itself lives on the outer stack, so it keeps
                // following. The action-level guard
                // (suppressPageTapUntil) covers the entries that
                // switch pages, for a flick that lifts before
                // any sample claims the page.
                .allowsHitTesting(!pageSwipeClaimed && !isCompletingPageSwipe)
            }
            .frame(width: geo.size.width, height: pageHeight)
            .contentShape(Rectangle())
            #if os(iOS)
            .simultaneousGesture(upNextPageGesture(pageHeight: pageHeight),
                                 including: pageSwipeAllowed ? .all : .none)
            // Only where the page can follow the finger: on the
            // lyrics page a vertical drag is a scroll, and arming
            // the guard there ate the next real tap.
            .simultaneousGesture(pageTapGuardGesture(),
                                 including: pageSwipeAllowed ? .all : .none)
            .onChange(of: pageSwipeAllowed) { allowed in
                // The gesture mask turning off mid-drag (queue
                // drained, panel opened, rotation) cancels the drag
                // without an onEnded: offset/claimed stayed behind
                // and the page sat displaced with a dead gesture.
                if !allowed { resetPageDrag() }
            }
            #endif
        }
        #if os(tvOS)
        // Warm paper player: ink chrome on the veiled backdrop.
        .environment(\.colorScheme, .light)
        .preferredColorScheme(.light)
        #elseif os(iOS)
        // The iPad player is an overlay. A preferredColorScheme would escape
        // to the app window, then flip the browsing page when this view exits.
        .environment(\.colorScheme, .dark)
        .preferredColorScheme(UIDevice.current.userInterfaceIdiom == .pad ? nil : .dark)
        #else
        .environment(\.colorScheme, .dark)
        #endif
        #if os(iOS) || os(tvOS)
        .modifier(OfflinePlaybackAlert(player: player, onDownloads: { openTrackDestination(.downloaded) },
            enabled: player.showNowPlaying))
        .modifier(MeteredDownloadAlert(enabled: player.showNowPlaying))
        .sheet(isPresented: $showsAudioEffects) {
            AudioEffectsView(initialTab: audioEffectsInitialTab)
        }
        #endif
        #if os(iOS) || os(tvOS)
        .task(id: currentArtworkURL) {
            await loadArtwork()
        }
        .task(id: player.currentTrack?.id) {
            await player.loadCurrentLyricsIfNeeded()
        }
        #endif
        .onChange(of: player.currentTrack?.id) { _ in
            if playlistTrack != nil { playlistTrack = player.currentTrack }
            iPadComments = iPadPanel == .comments
                ? player.currentTrack.map { SongCommentsStore(trackID: $0.id) } : nil
            #if os(iOS) || os(tvOS)
            if !isCompletingPageSwipe {
                pageDragOffset = 0
                // A natural advance mid-drag ends that drag; a stale
                // claim made the next horizontal drag follow the
                // finger vertically from its first point.
                pageSwipeClaimed = false
            }
            #endif
        }
        #if os(iOS) || os(tvOS)
        .onDisappear {
            // A queued swipe must not advance playback after the
            // player page is gone; invalidate the completion task.
            cancelPageSwipe()
        }
        .onChange(of: scenePhase) { phase in
            // Backgrounding mid-drag cancels the gesture without an
            // onEnded, same stuck-offset residue as a mask change.
            if phase != .active { resetPageDrag() }
        }
        #endif
        #if os(macOS)
        .onExitCommand {
            close()
        }
        #endif
        #if os(tvOS)
        // Siri Remote: Menu backs out one layer at a time (audio
        // sheet state, playlist/comments/queue panel, then the
        // player itself). System sheets/menus/popovers presented
        // from child views consume Menu themselves and never reach
        // this handler. Play/Pause toggles playback from anywhere
        // on the page; skipping/seeking are focusable buttons, so
        // directional presses keep moving focus.
        .onExitCommand {
            handleRemoteBack()
        }
        .onPlayPauseCommand {
            player.togglePlayPause()
        }
        #endif
    }

    private var hasLyricsColumn: Bool {
        if let lyrics = player.lyrics, !lyrics.isEmpty { return true }
        return player.lyrics == nil // still loading — keep layout stable
    }

    private func close() {
        #if os(iOS) || os(tvOS)
        if let dismissNowPlayingAction {
            dismissNowPlayingAction()
        } else {
            withAnimation(NowPlayingPresentationMetrics.presentationAnimation) {
                player.showNowPlaying = false
            }
        }
        #else
        player.showNowPlaying = false
        #endif
    }

    #if os(tvOS)
    private func handleRemoteBack() {
        if showsAudioEffects {
            showsAudioEffects = false
        } else if playlistTrack != nil {
            playlistTrack = nil
        } else if iPadPanel != .lyrics {
            iPadPanel = .lyrics
        } else {
            close()
        }
    }
    #endif

    private func openTrackDestination(_ destination: Destination) {
        #if os(iOS) || os(tvOS)
        // The artwork and the artist capsules are buttons on the
        // swipeable page; a swipe starting on either must not
        // also open it on release.
        if pageTapSuppressed {
            switch destination {
            case .album, .artist, .artistSection: return
            default: break
            }
        }
        if UIDevice.current.isPadOrTV,
           player.showNowPlaying,
           let dismissThen = dismissNowPlayingThenAction {
            dismissThen.perform { onOpenDestination(destination) }
            return
        }
        #endif
        onOpenDestination(destination)
    }

    // MARK: - Backdrop

    private var artworkImage: PlatformImage? {
        #if os(macOS)
        artworkStore.artwork
        #else
        loadedArtwork.image(for: currentArtworkURL)
        #endif
    }

    private var colors: ArtworkColors {
        #if os(macOS)
        artworkStore.colors
        #else
        artworkImage == nil ? .fallback : loadedArtworkColors
        #endif
    }


    @ViewBuilder
        private var backdrop: some View {
        #if os(iOS) || os(tvOS)
        if UIDevice.current.userInterfaceIdiom == .phone && usesPortraitLyricsInterface && !portraitShowsArtwork {
            // Batch 4: the lyrics page uses the reference's fixed neutral gray
            // instead of the artwork-driven fluid backdrop. Sampled from the
            // reference screenshot: top #7A787D, bottom #A2A0A5.
            LinearGradient(
                colors: [Color(red: 0.48, green: 0.47, blue: 0.49),
                         Color(red: 0.64, green: 0.63, blue: 0.65)],
                startPoint: .top, endPoint: .bottom
            )
            .ignoresSafeArea()
        } else {
            ZStack {
                NowPlayingFluidBackground(artwork: artworkImage, artworkKey: player.currentTrack?.album.picUrl,
                                          colors: colors, playing: player.isPlaying)
                    // tvOS: light fluid backdrop (brightness 0.98 vs dark
                    // 0.80, ceiling 0.82) under a warm-white veil, ink
                    // foreground — the dark variant read as near-black.
                    .environment(\.colorScheme, UIDevice.current.userInterfaceIdiom == .tv ? .light : backgroundColorScheme)
                #if os(tvOS)
                Theme.PlayerChrome.backdropVeil
                    .ignoresSafeArea()
                    .allowsHitTesting(false)
                    .accessibilityHidden(true)
                #endif
            }
        }
        #else
        NowPlayingFluidBackground(artwork: artworkImage, artworkKey: player.currentTrack?.album.picUrl,
                                  colors: colors, playing: player.isPlaying)
            .environment(\.colorScheme, backgroundColorScheme)
        #endif
    }

    #if os(iOS) || os(tvOS)
    private var currentArtworkURL: URL? {
        player.currentTrack?.album.picUrl?.resizedImageURL(1024)
    }

    private func loadArtwork() async {
        loadedArtworkColors = .fallback
        guard let urlString = player.currentTrack?.album.picUrl,
              let url = currentArtworkURL else {
            loadedArtwork = CachedImageState()
            return
        }
        loadedArtwork = CachedImageState(url: url)
        let image = await ImageCache.shared.image(for: url) { preview in
            applyArtwork(preview, for: url, cacheKey: urlString)
        }
        if let image { applyArtwork(image, for: url, cacheKey: urlString) }
    }

    private func applyArtwork(_ image: PlatformImage, for url: URL, cacheKey: String) {
        guard !Task.isCancelled, currentArtworkURL == url else { return }
        loadedArtwork.finish(image, for: url)
        loadedArtworkColors = ArtworkPalette.extract(from: image, cacheKey: cacheKey)
    }
    #endif

    // MARK: - Layouts

    /// Slider dimensions shared across devices; the iPhone also uses this spacing rhythm.
    private struct ControlMetrics {
        let scale: CGFloat
        /// Phone portrait only: the gaps below the progress bar were
        /// loose, so they give up exactly the lyric capsule's 40pt
        /// (16 + 24) instead of the artwork shrinking to make room.
        /// The controls sit lower and tighter; the artwork keeps the
        /// height it had before the capsule existed and never moves
        /// when the first lyric line appears.
        let compactGaps: Bool
        init(width: CGFloat, compactGaps: Bool = false) {
            scale = min(1.15, max(0.95, width / 356))
            self.compactGaps = compactGaps
        }
        init(scale: CGFloat, compactGaps: Bool = false) {
            self.scale = scale
            self.compactGaps = compactGaps
        }
        var progressHeight: CGFloat { 52 * scale }
        var progressGap: CGFloat { compactGaps ? max(6, 24 * scale - 16) : 24 * scale }
        var transportHeight: CGFloat { 82 * scale }
        var transportGap: CGFloat { compactGaps ? max(8, 36 * scale - 24) : 36 * scale }
        var utilityHeight: CGFloat { 50 * scale }
        var trackHeight: CGFloat { 7 * scale }
        var totalHeight: CGFloat {
            progressHeight + progressGap + transportHeight + transportGap + utilityHeight
        }
    }

    private func playbackControls<Utility: View>(width: CGFloat, animated: Bool = false,
                                                 metrics: ControlMetrics? = nil,
                                                 @ViewBuilder utility: () -> Utility) -> some View {
        let metrics = metrics ?? ControlMetrics(width: width)
        return VStack(spacing: 0) {
            controlLayer(animated: animated, offset: 180, showDelay: 0.025, hideDelay: 0.075) {
                NowPlayingScrubber(showsRemainingTime: true, rowHeight: metrics.progressHeight,
                                   trackHeight: metrics.trackHeight)
            }
            Color.clear.frame(height: metrics.progressGap)
            controlLayer(animated: animated, offset: 165, showDelay: 0.05, hideDelay: 0.05) {
                PlayerTransportControls(width: width, height: metrics.transportHeight)
            }
            Color.clear.frame(height: metrics.transportGap)
            controlLayer(animated: animated, offset: 128, showDelay: 0.10, hideDelay: 0) {
                utility().frame(height: metrics.utilityHeight)
            }
        }
        .frame(width: width)
    .fixedSize(horizontal: false, vertical: true)
    #if os(iOS) || os(tvOS)
    .background {
        Color.clear
            .frame(width: 1, height: 1)
            .accessibilityElement(children: .ignore)
            .accessibilityLabel("音量")
            .accessibilityValue("\(Int(systemVolume.fraction * 100))%")
            .accessibilityHint("按音量键调节，也可在控制中心调节")
    }
    #endif
    }

    @ViewBuilder
    private func controlLayer<Content: View>(animated: Bool, offset: CGFloat,
                                             showDelay: Double, hideDelay: Double,
                                             @ViewBuilder content: () -> Content) -> some View {
        #if os(iOS) || os(tvOS)
        if animated {
            portraitControlLayer(offset: offset, showDelay: showDelay, hideDelay: hideDelay, content: content)
        } else {
            content()
        }
        #else
        content()
        #endif
    }

    @ViewBuilder
    private func regularLayout(size: CGSize) -> some View {
        #if os(iOS) || os(tvOS)
        if UIDevice.current.userInterfaceIdiom == .phone {
            phoneRegularLayout(size: size)
        } else {
            iPadRegularLayout(size: size)
        }
        #else
        desktopRegularLayout(size: size)
        #endif
    }

    private func usesPortraitLayout(size: CGSize) -> Bool {
        #if os(iOS) || os(tvOS)
        return size.width < 600 || size.height > size.width
        #else
        return false
        #endif
    }

    private func singleColumnTrackHeader(width: CGFloat) -> some View {
        HStack(spacing: 12) {
            #if os(iOS) || os(tvOS)
            portraitArtworkLink(size: 72, expanded: false)
            #else
            artworkView(size: 72, cornerRadius: 12)
            #endif
            NowPlayingTrackInfoRow(
                onOpenDestination: openTrackDestination,
                largeMetadata: true,
                usesPortraitHeaderSizing: true,
                movesMoreToDeviceRow: true,
                showsMoreBesideFavorite: true,
                metadataWidth: max(0, width - 72 - 12 - (player.currentTrack == nil ? 0 : 132 + 3 * Theme.Spacing.small)),
                onAddToPlaylist: togglePlaylistPanel
            )
            .frame(maxWidth: .infinity)
        }
        .frame(width: width)
        .frame(minHeight: max(72, iPadMetadataHeight))
        .fixedSize(horizontal: false, vertical: true)
    }

    #if os(iOS) || os(tvOS)
    /// Shared vertical composition for iPad portrait and iPhone. The viewport
    /// reuses the landscape panels while the controls keep their own space.
    /// Arms the tap guard as soon as a drag reads as a page
    /// swipe, so the button under the touch-down cannot fire
    /// when the finger lifts. onEnded re-arms it for a flick
    /// whose samples coalesced past onChanged.
    #if os(iOS)
    private func pageTapGuardGesture() -> some Gesture {
        DragGesture(minimumDistance: 8, coordinateSpace: .global)
            .onChanged { value in
                guard UpNextSwipePlan.suppressesTap(
                    dx: Double(value.translation.width),
                    dy: Double(value.translation.height)) else { return }
                suppressPageTapUntil = Date().addingTimeInterval(0.8)
            }
            .onEnded { value in
                if UpNextSwipePlan.suppressesTap(
                    dx: Double(value.translation.width),
                    dy: Double(value.translation.height)) {
                    suppressPageTapUntil = Date().addingTimeInterval(0.8)
                }
            }
    }

    private func upNextPageGesture(pageHeight: CGFloat) -> some Gesture {
        DragGesture(minimumDistance: 8, coordinateSpace: .global)
            .onChanged { value in
                guard !isCompletingPageSwipe else { return }
                let dx = value.translation.width
                let dy = value.translation.height
                // Claim only an unmistakably vertical upward drag.
                // Horizontal slider and scrubber gestures keep their
                // own movement. Once claimed, the drag is direction-
                // locked: drifting sideways or back down follows the
                // finger (clamped at rest) instead of snapping the
                // page shut mid-gesture and jumping when it reclaims.
                guard pageSwipeClaimed || UpNextSwipePlan.claims(dx: Double(dx), dy: Double(dy)) else {
                    return
                }
                pageSwipeClaimed = true
                // Quantize to whole points: sub-point updates only re-render
                // the whole player (fluid backdrop, lyrics) for no visible gain.
                let offset = min(pageHeight, max(0, -dy)).rounded()
                if offset != pageDragOffset { pageDragOffset = offset }
            }
            .onEnded { value in
                let predictedUp = -value.predictedEndTranslation.height
                let wasClaimed = pageSwipeClaimed
                pageSwipeClaimed = false
                if isCompletingPageSwipe {
                    // The page is still sliding out; queue this swipe so a
                    // fast second flick is not swallowed by the animation.
                    // It must still be an upward vertical swipe: a
                    // horizontal drag that happens to drift up used to
                    // queue an advance here, where onChanged (which
                    // checks dominance) never runs.
                    if UpNextSwipePlan.shouldAdvanceOnEnd(
                           wasClaimed: false,
                           dx: Double(value.translation.width),
                           dy: Double(value.translation.height),
                           dragOffset: 0,
                           predictedDistance: Double(predictedUp),
                           pageHeight: Double(pageHeight)) {
                        pendingPageSwipeCount = min(pendingPageSwipeCount + 1, 20)
                    }
                    return
                }
                // Judge the release by its final translation too,
                // not only by whether an onChanged sample claimed
                // the page: a fast flick whose first sample was
                // diagonal (or whose samples coalesced) lifted
                // unclaimed and was dropped, leaving the same
                // song playing with no page movement at all.
                let shouldAdvance = UpNextSwipePlan.shouldAdvanceOnEnd(
                        wasClaimed: wasClaimed,
                        dx: Double(value.translation.width),
                        dy: Double(value.translation.height),
                        dragOffset: Double(pageDragOffset),
                        predictedDistance: Double(predictedUp),
                        pageHeight: Double(pageHeight))
                if shouldAdvance {
                    completeUpNextPageSwipe(pageHeight: pageHeight)
                } else {
                    withAnimation(.spring(response: 0.34, dampingFraction: 0.86)) {
                        pageDragOffset = 0
                    }
                }
            }
    }
    #endif

    /// Reset only the in-flight drag. Pending queued swipes and
    /// a completing slide survive transient gate/scene flips;
    /// clearing them dropped fast repeated swipes.
    private func resetPageDrag() {
        pageSwipeClaimed = false
        if !isCompletingPageSwipe { pageDragOffset = 0 }
    }

    /// Reset every piece of pager state and void the completion
    /// task, for the paths where the gesture dies without onEnded.
    private func cancelPageSwipe() {
        pageSwipeGeneration += 1
        pendingPageSwipeCount = 0
        isCompletingPageSwipe = false
        pageSwipeClaimed = false
        pageDragOffset = 0
    }

    private func completeUpNextPageSwipe(pageHeight: CGFloat) {
        guard !isCompletingPageSwipe else { return }
        isCompletingPageSwipe = true
        pageSwipeGeneration += 1
        let generation = pageSwipeGeneration
        let duration: TimeInterval = reducePlayerMotion ? 0.10 : 0.18
        withAnimation(.easeOut(duration: duration)) {
            pageDragOffset = pageHeight
        }
        // Advance immediately, not after the slide: the new track is in
        // place when the offset resets, and a refill that resolves
        // asynchronously (FM / Qishui continuation) must never hold the
        // page at full offset with the gesture dead while it loads —
        // that was the fast-swipe freeze (up to 6s on the preview page).
        player.next()
        Task { @MainActor in
            try? await Task.sleep(for: .seconds(duration))
            guard generation == pageSwipeGeneration else { return }
            pageDragOffset = 0
            isCompletingPageSwipe = false
            if pendingPageSwipeCount > 0 {
                pendingPageSwipeCount -= 1
                // Advance even if the preview is momentarily
                // unknown: next() arms the refill / toasts
                // instead of the queued swipe being discarded.
                completeUpNextPageSwipe(pageHeight: pageHeight)
            }
        }
    }
    private func portraitLayout(size: CGSize) -> some View {
        portraitControlsAutoHide(portraitLayoutContent(size: size), showsArtwork: portraitShowsArtwork)
    }

    private var portraitShowsArtwork: Bool {
        !showsSingleColumnLyrics && iPadPanel == .lyrics && playlistTrack == nil
    }

    /// The playback controls float over the lyrics and fade out after 3s of
    /// inactivity while playing. Shared by iPhone portrait and landscape.
    private func portraitControlsAutoHide<Content: View>(_ content: Content, showsArtwork: Bool) -> some View {
        content
            .onPreferenceChange(PortraitControlsHeightKey.self) { height in
                if height > 0 { portraitControlsHeight = height }
            }
            // Rotation swaps the layout subtree; keep the remembered collapse
            // state and only restart the idle timer. Artwork mode always shows them.
            .onAppear {
                if showsArtwork { registerPortraitControlsActivity() } else { restartPortraitControlsIdleTimer() }
            }
            .onChange(of: player.showNowPlaying) { shown in
                if shown { registerPortraitControlsActivity() }
            }
            .onChange(of: iPadPanel) { _ in registerPortraitControlsActivity() }
            .onChange(of: playlistTrack?.id) { _ in registerPortraitControlsActivity() }
            .onChange(of: usesPortraitLyricsInterface) { usesLyrics in
                // A track change clears lyrics while the next ones load; keep
                // collapsed controls hidden then. Reveal only for a song without lyrics.
                if usesLyrics || player.lyrics == nil {
                    restartPortraitControlsIdleTimer()
                } else {
                    registerPortraitControlsActivity()
                }
            }
            .onChange(of: player.currentTrack?.id) { _ in restartPortraitControlsIdleTimer() }
            .onChange(of: player.isPlaying) { _ in registerPortraitControlsActivity() }
            .onChange(of: playerVoiceOverEnabled) { _ in registerPortraitControlsActivity() }
    }

    private func portraitLayoutContent(size: CGSize) -> some View {
        let isNarrow = size.width < 600
        let inset: CGFloat = isNarrow ? 24 : min(72, size.width * 0.06)
        let width = max(0, min(size.width - inset * 2, 960))
        // The header and panels share the progress bar's width, as on Mac.
        let contentWidth = portraitControlsWidth(availableWidth: width)
        let showsFullControls = iPadPanel == .lyrics && playlistTrack == nil
        let showsArtwork = !showsSingleColumnLyrics && showsFullControls
        let lyricsVisible = !showsArtwork && portraitLyricsEntrancePresented
        // Lyrics, comments, queue and playlist are independent pages: the
        // artwork switches straight to a panel and back, never via the lyrics.
        let contentPage = currentContentPage
        let displayedPage = showsArtwork ? portraitPageBehindArtwork : contentPage
        let trackID = player.currentTrack?.id
        let lyricsPrepared = !showsFullControls || player.lyrics?.isEmpty != false
            || portraitPreparedLyricsTrackID == trackID
        return ZStack(alignment: .bottom) {
            // Keep the lyric viewport alive across artwork toggles. Recreating
            // its native text hosts during the transition stalls the first frames.
            VStack(spacing: isNarrow ? Theme.Spacing.small : Theme.Spacing.component) {
                singleColumnTrackHeader(width: contentWidth)
                .offset(y: showsArtwork && !reducePlayerMotion ? 40 : 0)
                .opacity(showsArtwork ? 0 : 1)
                .animation(PortraitPageMotion.header(presented: !showsArtwork, reduced: reducePlayerMotion),
                           value: showsArtwork)

                // Pages crossfade only while the panel is on screen; a page
                // chosen from the artwork is in place before the panel appears.
                playbackContentPanel(page: displayedPage,
                                     animated: !showsArtwork && !portraitArtworkWasShown)
                    .environment(\.nowPlayingLyricsPresented, !showsArtwork)
                    .environment(\.nowPlayingLyricsInitialFocusPrepared, {
                        guard player.currentTrack?.id == trackID else { return }
                        portraitPreparedLyricsTrackID = trackID
                    })
                    .environment(\.nowPlayingLyricsInterface, usesPortraitLyricsInterface ? NowPlayingLyricsInterface(
                        isVisible: !portraitControlsCollapsed,
                        bottomOverlayHeight: portraitControlsHeight,
                        onVisibilityChange: { setPortraitControlsVisible($0) },
                        onInteraction: togglePortraitControlsFromTap
                    ) : nil)
                    .padding(.bottom, usesPortraitLyricsInterface ? 0 : portraitControlsHeight)
                    // As on Mac, lyrics, comments, queue and playlist panels
                    // start at the header's leading edge with no own gutter.
                    .environment(\.nowPlayingFlushPanelEdges, true)
                    .overlay(alignment: .bottomTrailing) {
                        if iPadPanel == .lyrics && playlistTrack == nil {
                            iPadLyricsAnnotationButtons
                                .offset(y: portraitControlsCollapsed ? 64 : -portraitControlsHeight)
                                .scaleEffect(portraitControlsCollapsed ? 0.82 : 1)
                                .opacity(portraitControlsCollapsed ? 0 : 1)
                                .allowsHitTesting(!portraitControlsCollapsed)
                                .accessibilityHidden(portraitControlsCollapsed)
                                .animation(portraitInterfaceAnimation(duration: 0.24,
                                    delay: portraitControlsCollapsed ? 0.10 : 0), value: portraitControlsCollapsed)
                        }
                    }
                    .layoutPriority(-1)
                    .scaleEffect(!lyricsVisible && !reducePlayerMotion ? 0.90 : 1)
                    .animation(PortraitPageMotion.lyricsSpatial(reduced: reducePlayerMotion), value: lyricsVisible)
                    .opacity(lyricsVisible ? 1 : 0)
                    .animation(PortraitPageMotion.opacity(reduced: reducePlayerMotion), value: lyricsVisible)
            }
            .frame(width: contentWidth)
            .allowsHitTesting(!showsArtwork)
            .accessibilityHidden(showsArtwork)

            // Only the shown artwork page reports its title top:
            // hidden, this copy sits at a -300 offset and its
            // measured top poisoned the overlay clamp, squashing
            // the artwork on the way back to the artwork page.
            portraitArtworkContent(width: width, fullWidth: size.width,
                                   reportsMetadataTop: showsArtwork)
                .offset(y: showsArtwork || reducePlayerMotion ? 0 : -300)
                .opacity(showsArtwork ? 1 : 0)
                .allowsHitTesting(showsArtwork)
                .accessibilityHidden(!showsArtwork)
                .animation(reducePlayerMotion ? nil : PortraitPageMotion.smooth(
                    duration: showsArtwork ? 0.22 : 0.24).delay(showsArtwork ? 0.07 : 0), value: showsArtwork)

            // One controls tree remains in place for both content presentations.
            Group {
                if showsFullControls {
                    portraitPlaybackControls(width: width, allowsArtwork: true)
                } else {
                    portraitUtilityBar(allowsArtwork: true)
                        .frame(width: portraitControlsWidth(availableWidth: width),
                               height: ControlMetrics(width: portraitControlsWidth(availableWidth: width)).utilityHeight)
                }
            }
            .background {
                GeometryReader { controls in
                    Color.clear.preference(key: PortraitControlsHeightKey.self, value: controls.size.height)
                }
            }
            .allowsHitTesting(!showsFullControls || !portraitControlsCollapsed)
            .accessibilityHidden(showsFullControls && portraitControlsCollapsed)
        }
        .frame(width: width)
        .background {
            portraitArtworkContent(width: width, fullWidth: size.width, measuresArtwork: true)
                .hidden()
                .allowsHitTesting(false)
                .accessibilityHidden(true)
        }
        .overlay {
            portraitSharedArtwork(expanded: showsArtwork, headerLeading: (width - contentWidth) / 2, columnWidth: width, fullWidth: size.width)
        }
        .coordinateSpace(name: "NowPlayingPortraitArtwork")
        .onPreferenceChange(PortraitArtworkFrameKey.self) { frame in
            guard frame.width > 0, frame.height > 0,
                  frame.minX.isFinite, frame.minY.isFinite,
                  frame.width.isFinite, frame.height.isFinite else { return }
            if abs(frame.minX - portraitArtworkPageFrame.minX) > 0.5
                || abs(frame.minY - portraitArtworkPageFrame.minY) > 0.5
                || abs(frame.width - portraitArtworkPageFrame.width) > 0.5
                || abs(frame.height - portraitArtworkPageFrame.height) > 0.5 {
                portraitArtworkPageFrame = frame
            }
        }
        .onPreferenceChange(PortraitMetadataTopKey.self) { top in
            guard top > 0, top.isFinite else { return }
            if abs(top - portraitMetadataTop) > 0.5 {
                portraitMetadataTop = top
            }
        }
        .onChange(of: size) { _ in
            // A top measured at the previous size (rotation,
            // split-view resize) clamps against the wrong title
            // position until the next preference lands.
            portraitMetadataTop = 0
        }
        .padding(.top, UIDevice.current.userInterfaceIdiom == .pad ? 64 : 34)
        .padding(.bottom, 8)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .clipped()
        .onChange(of: contentPage) { page in
            if !showsArtwork { portraitPageBehindArtwork = page }
        }
        .onAppear { portraitArtworkWasShown = showsArtwork }
        .onChange(of: showsArtwork) { expanded in
            portraitArtworkWasShown = expanded
            registerPortraitControlsActivity()
            if !expanded { portraitPageBehindArtwork = contentPage }
            if expanded {
                portraitLyricsExitStartedAt = .now
                portraitLyricsEntrancePresented = false
                portraitLyricsEntranceStartedAt = nil
            } else {
                // Reversing an unfinished exit continues immediately.
                let reversesExit = portraitLyricsExitStartedAt.map {
                    $0.duration(to: .now) < .seconds(0.18)
                } ?? false
                portraitLyricsEntrancePresented = reversesExit || reducePlayerMotion
                portraitLyricsEntranceStartedAt = .now
            }
        }
        .task(id: showsArtwork) {
            guard showsArtwork, portraitPageBehindArtwork != .lyrics else { return }
            do { try await Task.sleep(for: .seconds(0.6)) } catch { return }
            guard showsArtwork else { return }
            portraitPageBehindArtwork = .lyrics
        }
        .task(id: PortraitLyricsEntranceID(expanded: showsArtwork, trackID: trackID, prepared: lyricsPrepared)) {
            guard !showsArtwork, !portraitLyricsEntrancePresented else { return }
            await Task.yield()
            let start = portraitLyricsEntranceStartedAt ?? .now
            let deadline = start.advanced(by: .seconds(reducePlayerMotion ? 0 : lyricsPrepared ? 0.07 : 0.35))
            do {
                let remaining = ContinuousClock.now.duration(to: deadline)
                if remaining > .zero { try await Task.sleep(for: remaining) }
                try Task.checkCancellation()
            } catch { return }
            portraitLyricsEntrancePresented = true
        }
        .accessibilityIdentifier("portraitNowPlaying")
    }

    /// Phone portrait shows the inset artwork card (and the compact
    /// bottom gaps / title actions that go with it); iPad portrait
    /// keeps its centred square card.
    private var portraitUsesPhoneArtworkCard: Bool {
        UIDevice.current.userInterfaceIdiom == .phone
    }

    // 胶囊只负责显示 + 点按回调；外层状态由 portraitArtworkContent 以闭包传入
    private struct NowPlayingLyricPreviewCapsule: View {
        @ObservedObject private var cursor = PlayerService.shared.lyricsCursor
        @EnvironmentObject private var player: PlayerService
        @Environment(\.colorSchemeContrast) private var contrast
        var onTap: () -> Void

        var body: some View {
            Group {
                if let idx = cursor.activeIndex, let lyrics = player.lyrics,
                   lyrics.lines.indices.contains(idx) {
                    let line = lyrics.lines[idx].text
                    Button(action: onTap) {
                        HStack(spacing: 8) {
                            Image(systemName: "mic.fill")
                                .font(.system(size: 13, weight: .semibold))
                            Text(line)
                                .font(.system(size: 15, weight: .medium))
                                .lineLimit(1)
                        }
                        .foregroundStyle(Theme.PlayerChrome.ink(0.92))
                        .padding(.horizontal, 16).padding(.vertical, 10)
                        .background(Capsule().fill(Theme.PlayerChrome.fill(contrast == .increased ? 0.30 : 0.22)))
                        .overlay(Capsule().stroke(Theme.PlayerChrome.stroke(contrast == .increased ? 0.5 : 0.3), lineWidth: 0.5))
                        .frame(maxWidth: .infinity, alignment: .leading)
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel("当前歌词：\(line)")
                    .accessibilityHint("切换到歌词页")
                    .accessibilityIdentifier("lyricPreviewCapsule")
                    .transition(.opacity)
                }
            }
            .animation(.easeInOut(duration: 0.2), value: cursor.activeIndex == nil)
        }
    }

/// Artwork occupies the space above metadata and the same playback controls.
    /// Its size follows the available height so small phones keep every control reachable.
    private func portraitArtworkContent(width: CGFloat, fullWidth: CGFloat, measuresArtwork: Bool = false, reportsMetadataTop: Bool = false) -> some View {
        GeometryReader { available in
            let controlsWidth = portraitControlsWidth(availableWidth: width)
            // Must match the metrics portraitPlaybackControls actually
            // renders with, or the placeholder below disagrees with the
            // real controls and the artwork column absorbs the error.
            let metrics = ControlMetrics(width: controlsWidth,
                                         compactGaps: portraitUsesPhoneArtworkCard)
            let controlsHeight = metrics.totalHeight
            let coverSize = max(0, min(width,
                available.size.height - controlsHeight - iPadMetadataHeight - 32))
            VStack(spacing: 0) {
                if portraitUsesPhoneArtworkCard {
                    portraitArtworkCardLink(fullWidth: fullWidth)
                        .background {
                            if measuresArtwork {
                                GeometryReader { geometry in
                                    Color.clear.preference(key: PortraitArtworkFrameKey.self,
                                        value: geometry.frame(in: .named("NowPlayingPortraitArtwork")))
                                }
                            }
                        }

                    NowPlayingTrackInfoRow(
                        onOpenDestination: openTrackDestination,
                        largeMetadata: true,
                        usesPortraitHeaderSizing: true,
                        usesArtworkPageSizing: true,
                        artistCapsule: true,
                        movesMoreToDeviceRow: true,
                        showsMoreBesideFavorite: true,
                        metadataWidth: max(0, controlsWidth - portraitMetadataActionsWidth),
                        onAddToPlaylist: togglePlaylistPanel
                    )
                    .frame(width: controlsWidth, alignment: .leading)
                    .frame(minHeight: iPadMetadataHeight)
                    .fixedSize(horizontal: false, vertical: true)
                    .background {
                        // Measure the visible title row (before its 20pt top
                        // padding) so the shared artwork overlay can be kept
                        // above it; the hidden measurement copy must not
                        // report a second, competing value.
                        if reportsMetadataTop {
                            GeometryReader { geometry in
                                Color.clear.preference(key: PortraitMetadataTopKey.self,
                                    value: geometry.frame(in: .named("NowPlayingPortraitArtwork")).minY)
                            }
                        }
                    }
                    .padding(.top, 20)
                    .padding(.bottom, 12)

                    NowPlayingLyricPreviewCapsule {
                        // Full-width and right where a swipe-up
                        // starts: without this, the swipe's
                        // release fired the capsule and landed
                        // on the lyrics page.
                        guard !pageTapSuppressed else { return }
                        var transaction = Transaction(animation: nil)
                        transaction.disablesAnimations = true
                        withTransaction(transaction) {
                            portraitControlsCollapsed = false
                        }
                        showsSingleColumnLyrics = iPadPanel == .lyrics && playlistTrack == nil
                            ? !showsSingleColumnLyrics : true
                        playlistTrack = nil
                        iPadPanel = .lyrics
                    }
                    // The capsule's 40pt is always accounted for so the
                    // first lyric line cannot move anything: the capsule
                    // is driven by the lyrics cursor alone, and its
                    // appearance used to grow this column by 40pt in a
                    // subview-only update — the visible title moved up
                    // while the shared artwork overlay's measured frame
                    // (from the hidden copy) and the metadata-top clamp
                    // did not move with it, and the artwork bottom edge
                    // covered the title top. The height does not come
                    // out of the artwork: compactGaps tightens the loose
                    // gaps under the progress bar by the same 40pt, so
                    // the artwork keeps its original height, the title
                    // stays put, and the progress bar and transport
                    // buttons sit lower in a tighter bottom half.
                    .frame(width: controlsWidth, height: 40, alignment: .leading)

                    Color.clear.frame(height: controlsHeight)
                        .accessibilityHidden(true)
                } else {
                    portraitArtworkLink(size: coverSize, expanded: true)
                        .background {
                            if measuresArtwork {
                                GeometryReader { geometry in
                                    Color.clear.preference(key: PortraitArtworkFrameKey.self,
                                        value: geometry.frame(in: .named("NowPlayingPortraitArtwork")))
                                }
                            }
                        }
                        .frame(maxWidth: .infinity, maxHeight: .infinity)

                    NowPlayingTrackInfoRow(
                        onOpenDestination: openTrackDestination,
                        largeMetadata: true,
                        usesPortraitHeaderSizing: true,
                        movesMoreToDeviceRow: true,
                        showsMoreBesideFavorite: true,
                        metadataWidth: max(0, controlsWidth - portraitMetadataActionsWidth),
                        onAddToPlaylist: togglePlaylistPanel
                    )
                    .frame(width: controlsWidth, alignment: .leading)
                    .frame(minHeight: iPadMetadataHeight)
                    .fixedSize(horizontal: false, vertical: true)
                    .background {
                        // Same title-top report as the phone
                        // branch: a large iPad card's bounce
                        // overflow (2.75% of ~960pt) exceeds the
                        // 20pt padding, so the overlay clamp must
                        // know where the title is here too.
                        if reportsMetadataTop {
                            GeometryReader { geometry in
                                Color.clear.preference(key: PortraitMetadataTopKey.self,
                                    value: geometry.frame(in: .named("NowPlayingPortraitArtwork")).minY)
                            }
                        }
                    }
                    .padding(.top, 20)
                    .padding(.bottom, 12)

                    Color.clear.frame(height: controlsHeight)
                        .accessibilityHidden(true)
                }
            }
            .frame(width: width, height: available.size.height)
        }
    }

    /// One overlay travels between the stationary artwork-page measurement and
    /// the 72pt song header; page details animate independently underneath it.
    @ViewBuilder
    private func portraitSharedArtwork(expanded: Bool, headerLeading: CGFloat, columnWidth: CGFloat, fullWidth: CGFloat) -> some View {
        if portraitArtworkPageFrame.width > 0 {
            let frame = expanded ? portraitArtworkPageFrame : CGRect(x: headerLeading, y: 0, width: 72, height: 72)
            let isPhoneCard = portraitUsesPhoneArtworkCard
            let pausedInset = expanded && !player.isPlaying && !isPhoneCard ? frame.width * (1 - 0.74) / 2 : 0
            let insetFrame = frame.insetBy(dx: pausedInset, dy: pausedInset)
            // Never let the overlay cover the song title: keep its bottom
            // edge at least the metadata row's 20pt top padding above the
            // measured title top. The stationary artwork frame comes from a
            // hidden measurement copy, while the title moves with the
            // visible copy (lyric capsule and artist row height changes,
            // entrance offset), so the two can disagree and the artwork
            // bottom edge would otherwise slice across the title. When the
            // frames agree this clamp is a no-op. (Computed as a ternary:
            // a mutating if inside @ViewBuilder is parsed as a View. Clamp
            // applies to both idioms: the iPad card bounce can also
            // reach the title.)
            let maxBottom = portraitMetadataTop - 20
            let clampedFrame = expanded && portraitMetadataTop > 0 && insetFrame.maxY > maxBottom
                ? CGRect(x: insetFrame.minX, y: insetFrame.minY,
                         width: insetFrame.width, height: max(0, maxBottom - insetFrame.minY))
                : insetFrame
            // Phone card is a constant framed size: exact card width
            // centred on the column, whatever the measured slot
            // reported, so it can never render full-bleed or drift.
            let cardWidth = max(0, fullWidth - NowPlayingArtworkCardMetrics.horizontalMargin * 2)
            let displayedFrame = expanded && isPhoneCard
                ? CGRect(x: (columnWidth - cardWidth) / 2, y: clampedFrame.minY,
                         width: cardWidth, height: clampedFrame.height)
                : clampedFrame
            NowPlayingPortraitArtwork(image: artworkImage, isArtworkPage: expanded, isPlaying: player.isPlaying, isPhoneCard: isPhoneCard, panelHeight: portraitArtworkPageFrame.height, trackID: player.currentTrack?.id, glowColor: colors.primary)
                .frame(width: displayedFrame.width, height: displayedFrame.height)
                .position(x: displayedFrame.midX, y: displayedFrame.midY)
                .animation(PortraitPageMotion.artwork(reduced: reducePlayerMotion), value: expanded)
                .allowsHitTesting(false)
                .accessibilityHidden(true)
        }
    }

    @ViewBuilder
    private func portraitArtworkLink(size: CGFloat, expanded: Bool) -> some View {
        if let album = player.currentTrack?.album, album.id != 0 {
            Button {
                openTrackDestination(.album(album.id))
            } label: {
                Color.clear
                    .frame(width: size, height: size)
                    .contentShape(RoundedRectangle(cornerRadius: 12, style: .continuous))
            }
            .buttonStyle(.plain)
            .playerArtworkFocus()
            .accessibilityLabel("打开专辑：\(album.name)")
            .accessibilityIdentifier(expanded ? "portraitLargeArtwork" : "portraitSmallArtwork")
        } else {
            Color.clear.frame(width: size, height: size)
                .allowsHitTesting(false)
                .accessibilityHidden(true)
        }
    }

    // 须 @ViewBuilder：无专辑时须回 Color.clear，否则 some View 无返回值编不过
    /// The phone artwork card's slot (tap target and the frame the
    /// shared artwork overlay is measured from): inset from both
    /// screen edges so the blurred backdrop frames the cover, but
    /// the flexible height is untouched, so the card is exactly as
    /// tall as the old full-bleed panel and nothing below it moves.
    /// The column centres this slot, so the overflow past the
    /// column width splits evenly into the two side margins.
    @ViewBuilder
    private func portraitArtworkCardLink(fullWidth: CGFloat) -> some View {
        let cardWidth = max(0, fullWidth - NowPlayingArtworkCardMetrics.horizontalMargin * 2)
        if let album = player.currentTrack?.album, album.id != 0 {
            Button {
                openTrackDestination(.album(album.id))
            } label: {
                Color.clear
                    .frame(width: cardWidth)
                    .frame(maxHeight: .infinity)
                    .contentShape(RoundedRectangle(cornerRadius: NowPlayingArtworkCardMetrics.cornerRadius,
                                                   style: .continuous))
            }
            .buttonStyle(.plain)
            .playerArtworkFocus()
            .accessibilityLabel("打开专辑：\(album.name)")
            .accessibilityIdentifier("portraitLargeArtwork")
        } else {
            Color.clear.frame(width: cardWidth).frame(maxHeight: .infinity)
                .allowsHitTesting(false)
                .accessibilityHidden(true)
        }
    }

    private var portraitMetadataActionsWidth: CGFloat {
        // Phone artwork page: compact 36pt action buttons with 2pt
        // gaps, so the title gets the freed 42pt and shows in full.
        // iPad card keeps 44pt buttons with small gaps.
        if player.currentTrack == nil { return 0 }
        return portraitUsesPhoneArtworkCard ? 3 * 36 + 3 * 2 : 132 + 3 * Theme.Spacing.small
    }

    private var usesPortraitLyricsInterface: Bool {
        iPadPanel == .lyrics && playlistTrack == nil && player.lyrics?.isEmpty == false
    }

    private func portraitControlsWidth(availableWidth: CGFloat) -> CGFloat {
        UIDevice.current.userInterfaceIdiom == .pad
            ? max(0, availableWidth) : max(0, min(availableWidth - 16, 420))
    }

    private func portraitPlaybackControls(width: CGFloat, allowsArtwork: Bool,
                                          metrics: ControlMetrics? = nil) -> some View {
        let controlsWidth = portraitControlsWidth(availableWidth: width)
        // Phone portrait tightens the bottom gaps (see ControlMetrics);
        // an explicit metrics (phone landscape) and iPad keep theirs.
        let metrics = metrics ?? ControlMetrics(width: controlsWidth,
                                                compactGaps: portraitUsesPhoneArtworkCard)
        return playbackControls(width: controlsWidth, animated: true, metrics: metrics) {
            portraitUtilityBar(allowsArtwork: allowsArtwork)
        }
        #if !os(tvOS)
        .background {
            Color.clear.contentShape(Rectangle()).onTapGesture {}
        }
        .background {
            NowPlayingControlsTouchObserver(isEnabled: !portraitControlsCollapsed) { active in
                portraitControlsInteractionActive = active
            }
        }
        #endif
        .onChange(of: portraitControlsInteractionActive) { _ in
            // Cancel the pending hide on touch-down; start a fresh idle interval
            // on release (including gesture cancellation), even after a long hold.
            registerPortraitControlsActivity()
        }
    }

    private func portraitControlLayer<Content: View>(
        offset: CGFloat, showDelay: Double, hideDelay: Double,
        @ViewBuilder content: () -> Content
    ) -> some View {
        content()
            .offset(y: portraitControlsCollapsed && !reducePlayerMotion ? offset : 0)
            .opacity(portraitControlsCollapsed ? 0 : 1)
            .animation(portraitInterfaceAnimation(duration: 0.24,
                delay: portraitControlsCollapsed ? hideDelay : showDelay), value: portraitControlsCollapsed)
    }

    private func portraitInterfaceAnimation(duration: Double, delay: Double = 0) -> Animation? {
        guard !reducePlayerMotion else { return nil }
        if #available(iOS 17, tvOS 17, *) {
            return .smooth(duration: duration).delay(delay)
        }
        // SwiftUI's smooth spring is unavailable on the deployment target.
        return .timingCurve(0.4, 0, 0.2, 1, duration: duration).delay(delay)
    }

    private func registerPortraitControlsActivity() {
        portraitControlsActivityGeneration &+= 1
        withAnimation(portraitInterfaceAnimation(duration: 0.34)) {
            portraitControlsCollapsed = false
        }
    }

    /// Restarts the 3s idle interval without revealing collapsed controls.
    private func restartPortraitControlsIdleTimer() {
        portraitControlsActivityGeneration &+= 1
    }

    /// Batch 4: the controls no longer hide, so a tap on blank lyric space
    /// only re-shows them (a no-op while they are already visible).
    /// Kept as the single target for the lyric-column background tap,
    /// the landscape background tap and the lyrics interface's onInteraction.
    private func togglePortraitControlsFromTap() {
        registerPortraitControlsActivity()
    }

    private func setPortraitControlsVisible(_ visible: Bool) {
        // Batch 4: the controls no longer auto-hide (no idle timer, no scroll
        // hide, no blank-tap hide). Hide requests from the scroll observer
        // and the old idle task are ignored; show requests still reveal.
        guard visible else { return }
        registerPortraitControlsActivity()
    }
    private func portraitUtilityBar(allowsArtwork: Bool) -> some View {
        HStack(spacing: 0) {
            CurrentPlaybackDeviceButton()
                .layoutPriority(-1)
            Spacer(minLength: 12)
            HStack(spacing: Theme.Spacing.small) {
                iPadPanelButton("text.bubble", label: "歌曲评论", selected: iPadPanel == .comments && playlistTrack == nil) {
                    if let track = player.currentTrack, iPadComments?.trackID != track.id {
                        iPadComments = SongCommentsStore(trackID: track.id)
                    }
                    iPadPanel = iPadPanel == .comments && playlistTrack == nil ? .lyrics : .comments
                    playlistTrack = nil
                }
                .disabled(player.currentTrack == nil)
                iPadPanelButton("list.bullet", label: "待播清单", selected: iPadPanel == .queue && playlistTrack == nil) {
                    iPadPanel = iPadPanel == .queue && playlistTrack == nil ? .lyrics : .queue
                    playlistTrack = nil
                }
                iPadPanelButton("quote.bubble", label: "歌词",
                                selected: iPadPanel == .lyrics && playlistTrack == nil
                                    && (!allowsArtwork || showsSingleColumnLyrics)) {
                    // Only the resident page layers animate. Do not propagate
                    // a layout animation into the lyric glyphs.
                    var transaction = Transaction(animation: nil)
                    transaction.disablesAnimations = true
                    withTransaction(transaction) {
                        portraitControlsCollapsed = false
                    }
                    if allowsArtwork {
                        showsSingleColumnLyrics = iPadPanel == .lyrics && playlistTrack == nil
                            ? !showsSingleColumnLyrics : true
                    }
                    playlistTrack = nil
                    iPadPanel = .lyrics
                }
                .accessibilityValue(iPadPanel == .lyrics && playlistTrack == nil
                    && (!allowsArtwork || showsSingleColumnLyrics) ? "已显示" : "已收起")
                .accessibilityHint(allowsArtwork ? "切换歌词与大封面" : "显示歌词")
                .accessibilityIdentifier("portraitLyricsToggle")
                iPadPanelButton("waveform", label: "音效",
                                selected: equalizer.configuration.enabled || soundEffects.isActive) {
                    audioEffectsInitialTab = .effects
                    showsAudioEffects = true
                }
                .accessibilityValue(soundEffects.isActive ? soundEffects.activePresetName : equalizer.activePresetName)
                .accessibilityHint("打开音效与十段均衡器")
                .accessibilityIdentifier("portraitAudioEffectsButton")
            }
            .fixedSize(horizontal: true, vertical: false)
        }
    }

    #endif

    private var currentContentPage: NowPlayingContentPage {
        if let playlistTrack { return .playlist(playlistTrack) }
        switch iPadPanel {
        case .lyrics: return .lyrics
        case .queue: return .queue
        case .comments: return .comments
        }
    }

    private var playbackContentPanel: some View {
        playbackContentPanel(page: currentContentPage, animated: true)
    }

    /// Shows exactly one page. Only the outgoing and incoming pages take part
    /// in a switch; nothing else is mounted underneath.
    private func playbackContentPanel(page: NowPlayingContentPage, animated: Bool) -> some View {
        ZStack {
            switch page {
            case .playlist(let track):
                NowPlayingAddToPlaylistColumn(track: track) { playlistTrack = nil }
                    .id(track.id)
                    .transition(.opacity)
            case .comments:
                if let track = player.currentTrack, let comments = iPadComments,
                   comments.trackID == track.id {
                    SongCommentsColumn(track: track, model: comments)
                        .id(track.id)
                        .transition(.opacity)
                }
            case .queue:
                IOSInlinePlaybackQueueView()
                    .transition(.opacity)
            case .lyrics:
                lyricsPanelContent
                    .transition(.opacity)
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .animation(animated ? .easeInOut(duration: 0.24) : nil, value: page)
    }

    @ViewBuilder
    private var lyricsPanelContent: some View {
        if hasLyricsColumn || player.lyrics?.isInstrumental == true {
            lyricsColumn
        } else {
            VStack(spacing: Theme.Spacing.control) {
                Image(systemName: "quote.bubble")
                    .font(.system(size: 32, weight: .light))
                Text("暂无歌词")
                    .font(.subheadline)
            }
            .foregroundStyle(Theme.PlayerChrome.ink(0.5))
        }
    }

    private func iPadRegularLayout(size: CGSize) -> some View {
        // Cover, controls and gaps are solved together so tall viewports
        // scale and center the column instead of leaving a hole above the footer.
        let plan = NowPlayingSplitColumnPlan(size: size, metadataHeight: iPadMetadataHeight)
        let layout = plan.geometry
        let footerHeight = plan.footerHeight
        return HStack(spacing: 0) {
            playbackControlColumn(plan: plan, columnWidth: layout.halfWidth,
                                  onAddToPlaylist: togglePlaylistPanel)
                .frame(height: layout.contentHeight, alignment: .top)
            VStack(spacing: Theme.Spacing.small) {
                playbackContentPanel
                    .environment(\.nowPlayingFlushPanelEdges, true)
                    // Right column inner gutter on TV: flush edges
                    // put lyrics/queue text hard against the
                    // centre divider.
                    .padding(.leading, TVLayout.isTV ? 36 : 0)
                    .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
                HStack {
                    Spacer(minLength: 0)
                    splitLyricsAnnotationButtons
                }
                .frame(height: footerHeight, alignment: .bottom)
                .accessibilityElement(children: .contain)
                .accessibilityIdentifier("splitPlayerRightFooter")
            }
            .frame(width: layout.panelWidth, height: layout.contentHeight)
            .padding(.trailing, layout.horizontalInset)
        }
        .frame(width: size.width, height: layout.contentHeight, alignment: .top)
        .padding(.top, layout.top)
        .padding(.bottom, layout.verticalInset)
        .frame(width: size.width, height: size.height, alignment: .top)
    }

    #if os(iOS) || os(tvOS)
    /// iPhone landscape: the left column only carries the artwork and song
    /// actions; the right column mirrors portrait, with the playback controls
    /// floating over the lyrics and fading out after 3s of inactivity.
    private func phoneRegularLayout(size: CGSize) -> some View {
        // Same split rules as iPad and Mac: the halves meet at the centered
        // handle, and the cover keeps equal margins on both sides.
        let metadataSpacing: CGFloat = 14
        func geometry(reserving reserved: CGFloat) -> NowPlayingSplitGeometry {
            NowPlayingSplitGeometry(size: size, reservedLeftHeight: reserved,
                                    handleWidth: NowPlayingPresentationMetrics.indicatorWidth,
                                    handleToContentSpacing: 16,
                                    preferredHorizontalInset: 20)
        }
        // Content height does not depend on the reserved height.
        let contentHeight = geometry(reserving: 0).contentHeight
        // Landscape height is scarce; size the controls by height so the
        // lyrics keep a usable band while the controls are showing.
        let metrics = ControlMetrics(scale: min(1, max(0.72, contentHeight * 0.62 / 244)))
        // The song row shares its center line with the right column's bottom
        // utility bar (device, comments, queue, lyrics), so the playlist and
        // favorite buttons sit level with them. A taller row may reach into
        // the bottom inset rather than shrink the cover.
        let rowBottomInset = max(-geometry(reserving: 0).verticalInset,
                                 (metrics.utilityHeight - iPadMetadataHeight) / 2)
        let rowHeight = iPadMetadataHeight + metadataSpacing + rowBottomInset
        let layout = geometry(reserving: rowHeight)
        let leftWidth = layout.halfWidth
        let rightWidth = layout.panelWidth
        let coverSize = max(0, min(layout.playerWidth, contentHeight - rowHeight))
        let content = HStack(spacing: 0) {
            VStack(spacing: 0) {
                artworkView(size: coverSize)
                    .accessibilityIdentifier("landscapePlayerArtwork")
                Spacer(minLength: metadataSpacing)
                NowPlayingTrackInfoRow(onOpenDestination: openTrackDestination,
                                       largeMetadata: true, movesMoreToDeviceRow: true,
                                       showsMoreBesideFavorite: true,
                                       onAddToPlaylist: togglePlaylistPanel)
                    .frame(width: coverSize, height: iPadMetadataHeight)
                    .offset(y: -rowBottomInset)
            }
            .frame(width: leftWidth, height: contentHeight)

            landscapeLyricsColumn(width: rightWidth, metrics: metrics)
                .frame(width: rightWidth, height: contentHeight)
                .padding(.trailing, layout.horizontalInset)
        }
        .frame(width: size.width, height: contentHeight, alignment: .top)
        .padding(.top, layout.top)
        .padding(.bottom, layout.verticalInset)
        .frame(width: size.width, height: size.height, alignment: .top)
        .background {
            // All blank page space, including the margins and safe-area
            // edges, toggles the controls like blank lyric space. The
            // artwork, buttons and lyric lines keep their own taps.
            Color.clear
                .contentShape(Rectangle())
                #if !os(tvOS)
                .onTapGesture { togglePortraitControlsFromTap() }
                #endif
                .ignoresSafeArea()
                .accessibilityHidden(true)
        }
        .accessibilityIdentifier("landscapeNowPlaying")
        return portraitControlsAutoHide(content, showsArtwork: false)
    }

    private func landscapeLyricsColumn(width: CGFloat, metrics: ControlMetrics) -> some View {
        // portraitControlsWidth subtracts 16pt on iPhone; add it back so the
        // controls span the whole column.
        let controlsWidth = width + 16
        let showsFullControls = iPadPanel == .lyrics && playlistTrack == nil
        return ZStack(alignment: .bottom) {
            playbackContentPanel
                .environment(\.nowPlayingLyricsInterface, usesPortraitLyricsInterface ? NowPlayingLyricsInterface(
                    isVisible: !portraitControlsCollapsed,
                    bottomOverlayHeight: portraitControlsHeight,
                    onVisibilityChange: { setPortraitControlsVisible($0) },
                    onInteraction: togglePortraitControlsFromTap
                ) : nil)
                .padding(.bottom, usesPortraitLyricsInterface ? 0 : portraitControlsHeight)
                .environment(\.nowPlayingFlushPanelEdges, true)
                .overlay(alignment: .bottomTrailing) {
                    if iPadPanel == .lyrics && playlistTrack == nil {
                        iPadLyricsAnnotationButtons
                            .offset(y: portraitControlsCollapsed ? 64 : -portraitControlsHeight)
                            .scaleEffect(portraitControlsCollapsed ? 0.82 : 1)
                            .opacity(portraitControlsCollapsed ? 0 : 1)
                            .allowsHitTesting(!portraitControlsCollapsed)
                            .accessibilityHidden(portraitControlsCollapsed)
                            .animation(portraitInterfaceAnimation(duration: 0.24,
                                delay: portraitControlsCollapsed ? 0.10 : 0), value: portraitControlsCollapsed)
                    }
                }

            // Playlist, comments and queue panels keep only the bottom bar, as in portrait.
            Group {
                if showsFullControls {
                    portraitPlaybackControls(width: controlsWidth, allowsArtwork: false, metrics: metrics)
                } else {
                    portraitUtilityBar(allowsArtwork: false)
                        .frame(width: portraitControlsWidth(availableWidth: controlsWidth),
                               height: metrics.utilityHeight)
                }
            }
            .background {
                GeometryReader { controls in
                    Color.clear.preference(key: PortraitControlsHeightKey.self, value: controls.size.height)
                }
            }
            .allowsHitTesting(!showsFullControls || !portraitControlsCollapsed)
            .accessibilityHidden(showsFullControls && portraitControlsCollapsed)
        }
    }
    #endif

    private func lyricsPanelSelected(singleColumn: Bool) -> Bool {
        #if os(macOS)
        return iPadPanel == .lyrics && playlistTrack == nil
            && (!singleColumn || showLyricsOnMobile)
        #else
        return iPadPanel == .lyrics && playlistTrack == nil
        #endif
    }

    private func playbackPanelButtons(singleColumn: Bool = false) -> some View {
        HStack(spacing: Theme.Spacing.small) {
                iPadPanelButton("text.bubble", label: "歌曲评论", selected: iPadPanel == .comments && playlistTrack == nil) {
                    if let track = player.currentTrack, iPadComments?.trackID != track.id {
                        iPadComments = SongCommentsStore(trackID: track.id)
                    }
                    iPadPanel = iPadPanel == .comments && playlistTrack == nil ? .lyrics : .comments
                    playlistTrack = nil
                }
                .disabled(player.currentTrack == nil)
                iPadPanelButton("list.bullet", label: "播放队列", selected: iPadPanel == .queue && playlistTrack == nil) {
                    iPadPanel = iPadPanel == .queue && playlistTrack == nil ? .lyrics : .queue
                    playlistTrack = nil
                }
                iPadPanelButton("quote.bubble", label: "歌词", selected: lyricsPanelSelected(singleColumn: singleColumn)) {
                    #if os(macOS)
                    // A second tap returns the single-column player to its large artwork.
                    showLyricsOnMobile = singleColumn ? !lyricsPanelSelected(singleColumn: true) : true
                    #else
                    showLyricsOnMobile = true
                    #endif
                    playlistTrack = nil
                    iPadPanel = .lyrics
                }
        }
    }

    private var splitLyricsAnnotationButtons: some View {
        HStack(spacing: Theme.Spacing.small) {
            if iPadPanel == .lyrics && playlistTrack == nil {
                lyricsAnnotationButtonContents
            }
        }
        #if os(tvOS)
        .frame(height: 56)
        #else
        .frame(height: 44)
        #endif
        .accessibilityIdentifier("splitLyricsAnnotationControls")
    }

    private func togglePlaylistPanel() {
        guard !pageTapSuppressed else { return }
        guard !ImunServerAPI.isConfigured else {
            ToastCenter.shared.show("imun 模式暂不支持添加到平台歌单")
            return
        }
        playlistTrack = playlistTrack == nil ? player.currentTrack : nil
    }

    private var iPadLyricsAnnotationButtons: some View {
        VStack(spacing: Theme.Spacing.small) {
            lyricsAnnotationButtonContents
        }
    }

    @ViewBuilder
    private var lyricsAnnotationButtonContents: some View {
        #if os(iOS)
        iPadPanelButton("sparkles", label: "绘光歌词",
                        selected: settings.lyricsStyle == .huiguang) {
            settings.lyricsStyle = settings.lyricsStyle == .huiguang ? .classic : .huiguang
        }
        .accessibilityValue(settings.lyricsStyle == .huiguang ? "已开启" : "已关闭")
        .accessibilityHint("切换绘光歌词样式")
        .accessibilityIdentifier("lyricsStyleHuiguangButton")
        #endif
        if hasLyricsRomaji {
            iPadPanelButton("", label: "罗马音",
                            selected: settings.lyricsAnnotation == .romaji,
                            customIcon: Image("LyricsRomaji").renderingMode(.template)) {
                settings.lyricsAnnotation = settings.lyricsAnnotation == .romaji ? .off : .romaji
            }
            .accessibilityValue(settings.lyricsAnnotation == .romaji ? "已显示" : "已隐藏")
            .accessibilityHint("切换罗马音的显示")
            .accessibilityIdentifier("iPadLyricsRomajiButton")
        }
        if hasLyricsTranslation {
            iPadPanelButton("translate", label: "歌词翻译",
                            selected: settings.showLyricsTranslation,
                            customIcon: Image("LyricsLanguages").renderingMode(.template)) {
                settings.showLyricsTranslation.toggle()
            }
            .accessibilityValue(settings.showLyricsTranslation ? "已显示" : "已隐藏")
            .accessibilityHint("切换歌词翻译的显示")
            .accessibilityIdentifier("iPadLyricsTranslationButton")
        }
    }

    private var hasLyricsRomaji: Bool {
        player.lyrics?.lines.contains { line in
            guard let romaji = line.romaji else { return false }
            return !romaji.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
        } == true
    }

    private var hasLyricsTranslation: Bool {
        player.lyrics?.lines.contains { line in
            guard let translation = line.translation else { return false }
            return !translation.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
        } == true
    }

    private func iPadPanelButton(_ icon: String, label: String, selected: Bool,
                                 customIcon: Image? = nil,
                                 action: @escaping () -> Void) -> some View {
        // The lyrics / queue / comments toggles sit on the
        // swipeable artwork page; a swipe starting on one must
        // not switch panels on release. The guard is only armed
        // by a phone artwork-page swipe, so iPad and landscape
        // taps are unaffected.
        Button(action: { if !pageTapSuppressed { action() } }) {
            Group {
                if let customIcon {
                    customIcon.resizable()
                        .scaledToFit()
                        .frame(width: 28, height: 20)
                } else {
                    Image(systemName: icon)
                        #if os(tvOS)
                        .font(.system(size: 26, weight: .medium))
                        #else
                        .font(.system(size: 20, weight: .medium))
                        #endif
                }
            }
                .foregroundStyle(Theme.PlayerChrome.ink(selected ? 1 : 0.65))
                #if os(tvOS)
                .frame(width: 56, height: 56)
                #else
                .frame(width: 44, height: 44)
                #endif
                .background {
                    RoundedRectangle(cornerRadius: 10, style: .continuous)
                        .fill(Theme.PlayerChrome.fill(selected ? 0.16 : 0))
                        .padding(3)
                }
                .contentShape(Rectangle())
        }
        .buttonStyle(.pressable)
        .tvFocusLift()
        .animation(reducePlayerMotion ? nil : .easeInOut(duration: 0.2), value: selected)
        .accessibilityLabel(label)
        .accessibilityAddTraits(selected ? [.isSelected] : [])
    }

    private func playbackControlColumn(plan: NowPlayingSplitColumnPlan, columnWidth: CGFloat,
                                       onAddToPlaylist: (() -> Void)? = nil) -> some View {
        let controlsWidth = plan.controlsWidth
        #if os(tvOS)
        let trackHeight: CGFloat = 9
        // 10-foot UI: iPad metadata/glyph sizes read small across a room.
        let metadataBoost: CGFloat = 1.3
        let glyphScale = max(plan.scale, 1.6)
        #else
        let trackHeight = 7 * min(1.1, plan.scale)
        let metadataBoost: CGFloat = 1
        let glyphScale = plan.scale
        #endif
        return VStack(spacing: 0) {
            Color.clear.frame(height: plan.topPadding)
            artworkView(size: plan.coverSize)
                .accessibilityIdentifier("splitPlayerArtwork")
                .padding(.bottom, plan.artworkGap)
            VStack(spacing: 0) {
                NowPlayingTrackInfoRow(onOpenDestination: openTrackDestination,
                                       largeMetadata: true, movesMoreToDeviceRow: true,
                                       showsMoreBesideFavorite: true,
                                       metadataScale: plan.scale * iPadMetadataHeight
                                           / NowPlayingSplitColumnPlan.baseMetadataHeight
                                           * metadataBoost,
                                       onAddToPlaylist: onAddToPlaylist)
                    .frame(height: plan.metadataHeight)
                    .padding(.bottom, plan.metadataGap)
                NowPlayingScrubber(showsRemainingTime: true, rowHeight: plan.progressHeight,
                                   trackHeight: trackHeight)
                    .padding(.bottom, plan.progressGap)
                PlayerTransportControls(width: controlsWidth, height: plan.transportHeight,
                                        maxGlyphScale: glyphScale,
                                        prefersDefaultFocus: true)
            }
            .fixedSize(horizontal: false, vertical: true)
            .frame(width: controlsWidth)
            Spacer(minLength: NowPlayingSplitColumnPlan.minimumFooterGap)
            HStack {
                CurrentPlaybackDeviceButton()
                    .layoutPriority(-1)
                Spacer(minLength: 0)
                playbackPanelButtons()
            }
            .frame(width: controlsWidth, height: plan.footerHeight)
            .accessibilityElement(children: .contain)
            .accessibilityIdentifier("splitPlayerLeftFooter")
        }
        .frame(width: columnWidth)
    #if os(iOS) || os(tvOS)
    .background {
        Color.clear
            .frame(width: 1, height: 1)
            .accessibilityElement(children: .ignore)
            .accessibilityLabel("音量")
            .accessibilityValue("\(Int(systemVolume.fraction * 100))%")
            .accessibilityHint("按音量键调节，也可在控制中心调节")
    }
    #endif
    }

    private func desktopRegularLayout(size: CGSize) -> some View {
        iPadRegularLayout(size: size)
    }

    private func compactLayout(size: CGSize) -> some View {
        let width = max(0, min(size.width - 64, 420))
        let artworkDim = max(0, min(width, size.height - 380))
        let metrics = ControlMetrics(width: width)
        let showsContentPanel = showLyricsOnMobile || playlistTrack != nil || iPadPanel != .lyrics
        return VStack(spacing: Theme.Spacing.small) {
            if showsContentPanel {
                singleColumnTrackHeader(width: width)
                playbackContentPanel
                    .environment(\.nowPlayingFlushPanelEdges, true)
                    .frame(maxHeight: .infinity)
            } else {
                artworkView(size: artworkDim)
                    .frame(maxHeight: .infinity)
            }
            if !showsContentPanel {
                NowPlayingTrackInfoRow(onOpenDestination: openTrackDestination,
                                       largeMetadata: true, usesPortraitHeaderSizing: true,
                                       movesMoreToDeviceRow: true, showsMoreBesideFavorite: true,
                                       onAddToPlaylist: togglePlaylistPanel)
            }
            NowPlayingScrubber(showsRemainingTime: true, rowHeight: metrics.progressHeight,
                               trackHeight: metrics.trackHeight)
                .frame(width: width)
            PlayerTransportControls(width: width)
            HStack {
                CurrentPlaybackDeviceButton(showsName: false)
                Spacer()
                playbackPanelButtons(singleColumn: true)
            }
        }
        .frame(width: width)
        .padding(.top, 34)
        .padding(.bottom, 16)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }

    // MARK: - Views

    private func artworkView(size: CGFloat, cornerRadius: CGFloat? = nil) -> some View {
        Group {
            if let album = player.currentTrack?.album, album.id != 0, !album.name.isEmpty {
                Button {
                    openTrackDestination(.album(album.id))
                } label: {
                    artworkSurface(size: size, cornerRadius: cornerRadius)
                }
                .buttonStyle(.plain)
                .playerArtworkFocus()
                .accessibilityLabel("打开专辑：\(album.name)")
            } else {
                artworkSurface(size: size, cornerRadius: cornerRadius)
            }
        }
    }

    private func artworkSurface(size: CGFloat, cornerRadius: CGFloat? = nil) -> some View {
        ZStack {
            Rectangle()
                .fill(Theme.PlayerChrome.fill(0.06))
                .overlay(
                    Image(systemName: "music.note")
                        .font(.system(size: 48, weight: .light))
                        .foregroundStyle(Theme.PlayerChrome.ink(0.3))
                )
            if let artworkImage {
                Image(platformImage: artworkImage)
                    .resizable()
                    .aspectRatio(contentMode: .fill)
                    .transition(.opacity)
            }
        }
        .modifier(PlayerArtworkFrame(size: size, style: .detail, cornerRadius: cornerRadius))
        .shadow(color: .black.opacity(Theme.PlayerChrome.karaokeFloor > 0.3 ? 0.2 : 0.45), radius: 36, y: 18)
        .animation(reducePlayerMotion ? nil : .easeIn(duration: 0.25), value: artworkImage != nil)
        .scaleEffect(player.isPlaying ? 1 : 0.95)
        .animation(reducePlayerMotion ? nil : AppAnimation.bouncy, value: player.isPlaying)
    }

    // MARK: - Lyrics column

    @ViewBuilder
    private var lyricsColumn: some View {
        if let lyrics = player.lyrics, !lyrics.isEmpty {
            AppleMusicLyricsColumn(lyrics: lyrics)
                .id(player.currentTrack?.id)
        } else if player.lyrics?.isInstrumental == true {
            VStack(spacing: 10) {
                Image(systemName: "music.quarternote.3")
                    .font(.system(size: 36, weight: .light))
                    .foregroundStyle(Theme.PlayerChrome.ink(0.4))
                Text("纯音乐，请欣赏")
                    .font(.system(size: 15))
                    .foregroundStyle(Theme.PlayerChrome.ink(0.6))
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
        } else if player.lyrics != nil {
            Text("暂无歌词")
                .foregroundStyle(Theme.PlayerChrome.ink(0.6))
                .frame(maxWidth: .infinity, maxHeight: .infinity)
        } else {
            VStack(spacing: Theme.Spacing.control) {
                #if os(iOS) || os(tvOS)
                if player.lyricsLoadFailed {
                    Text("歌词加载失败")
                        .foregroundStyle(Theme.PlayerChrome.ink(0.6))
                    Button("重新加载") {
                        Task { await player.loadCurrentLyricsIfNeeded() }
                    }
                    .buttonStyle(.bordered)
                    .tint(Theme.PlayerChrome.ink())
                } else {
                    ProgressView().controlSize(.small).tint(Theme.PlayerChrome.ink())
                }
                #else
                ProgressView().controlSize(.small).tint(Theme.PlayerChrome.ink())
                #endif
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
    }


}


/// The main lyric line. Renders karaoke-style per-character highlighting from
/// verbatim (`yrc`) timings, driven live by the player, when the line is active
/// and verbatim data exists; otherwise a plain line.
///
/// Whether the line carries furigana is `LyricText`'s decision; the wipe is
/// handed down as per-character opacity so it reads the same either way.
struct LyricMainText: View {
    let line: LyricLine
    let isActive: Bool
    let size: CGFloat
    let weight: Font.Weight
    let verbatim: Bool
    var inactiveOpacity: Double = 0.45
    var alignment: NSTextAlignment = .left
    var body: some View {
        let words = line.words ?? []
        let karaoke = isActive && verbatim && !words.isEmpty
        // The same static typesetting owns row geometry in both modes. Per-
        // frame karaoke drawing is an overlay and cannot resize the scroll rows.
        LyricText(
            line: line, size: size, weight: weight,
            color: Theme.PlayerChrome.ink(isActive ? 1 : (verbatim ? min(inactiveOpacity, 0.25) : inactiveOpacity)),
        alignment: alignment
    )
    .opacity(karaoke ? 0 : 1)
    .overlay(alignment: alignment == .center ? .top : .topLeading) {
            if karaoke {
                ActiveKaraokeLyricText(line: line, words: words, size: size, weight: weight, alignment: alignment)
                    .allowsHitTesting(false)
                    .accessibilityHidden(true)
            }
        }
        .accessibilityRepresentation { Text(line.text.isEmpty ? "♪" : line.text) }
    }

    /// One opacity per character of `line.text`: sung characters are bright,
    /// the current one fades in, unsung stay dim.
    static func alphas(for line: LyricLine, words: [LyricWord], at time: TimeInterval) -> [Double] {
        let syllables = words.map {
            LyricSyllable(text: $0.text, startTime: $0.start, endTime: $0.end)
        }
        let timing = MainActor.assumeIsolated { TimedLyricTextBuilder.attributes(from: syllables) }
        let alphas = timing.map {
            let progress = LyricHighlightRevealProgress.progress(
                playbackTime: time, timing: $0, detectionMode: .character,
                durationThreshold: 0.95)
            return Theme.PlayerChrome.karaokeFloor + (1 - Theme.PlayerChrome.karaokeFloor) * progress
        }
        let joined = words.map(\.text).joined()
        guard joined.count != line.text.count else { return alphas }
        let leading = joined.count - joined.drop(while: \.isWhitespace).count
        return Array(alphas.dropFirst(leading).prefix(line.text.count))
    }
}

private struct ActiveKaraokeLyricText: View {
    let line: LyricLine
    let words: [LyricWord]
    let size: CGFloat
    let weight: Font.Weight
    var alignment: NSTextAlignment = .left
    @EnvironmentObject private var player: PlayerService
    @ObservedObject private var cursor = PlayerService.shared.lyricsCursor
    @ObservedObject private var windowVisibility = MainWindowVisibility.shared
    @Environment(\.scenePhase) private var scenePhase
    @Environment(\.nowPlayingLyricsPresented) private var lyricsPresented

    private var allowsAnimation: Bool {
        #if os(iOS) || os(tvOS)
        // KaraokeLineView suspends on didEnterBackground and resumes on
        // didBecomeActive itself. On iPadOS 16 the scenePhase environment
        // inside the equatable lyric row stays `.background` after returning,
        // which froze the active line's wipe.
        return true
        #else
        // A visible Mac window keeps singing when another app takes focus.
        return scenePhase != .background
        #endif
    }

    var body: some View {
        // Native display-link drawing on iOS too: SwiftUI never receives a
        // playback tick or re-lays out LazyVStack during a karaoke wipe.
        KaraokeLyricLine(
            line: line, words: words, size: size, weight: weight,
            alignment: alignment,
            playing: lyricsPresented && player.isPlaying && windowVisibility.isVisible && allowsAnimation
    )
        .padding(-8) // Native drawing reserves room for glow and lifted ascenders.
        .id(cursor.seekRevision)
    }
}

// MARK: - Track info row

private struct NowPlayingTrackInfoRow: View {
    @EnvironmentObject private var player: PlayerService
    @EnvironmentObject private var account: AccountStore
    @Environment(\.playlistPanelSelected) private var playlistPanelSelected
    /// The track the add-to-playlist sheet was opened for, captured
    /// at tap time: reading `player.currentTrack` in the sheet body
    /// retargeted the sheet when the song ended while it was open,
    /// so tapping a list added the next song instead.
    @State private var addToPlaylistTrack: Track?
    @Environment(\.colorSchemeContrast) private var contrast
    let onOpenDestination: (Destination) -> Void
    var metadataOnly = false
    var actionsOnly = false
    var largeMetadata = false
    var usesPortraitHeaderSizing = false
    var usesArtworkPageSizing = false
    var artistCapsule = false
    var movesMoreToDeviceRow = false
    var showsMoreBesideFavorite = false
    var metadataWidth: CGFloat? = nil
    /// Split player: metadata text follows the cover scale (Dynamic Type included).
    var metadataScale: CGFloat? = nil
    var onAddToPlaylist: (() -> Void)? = nil

    private var titleFont: Font {
        if let metadataScale { return .system(size: 17 * metadataScale, weight: .semibold) }
        if usesArtworkPageSizing { return .system(size: 30, weight: .bold) }
        return usesPortraitHeaderSizing ? .title3.weight(.semibold) : (largeMetadata ? Theme.Typography.cardTitle : Theme.Typography.trackTitle)
    }

    private var subtitleFont: Font {
        if let metadataScale { return .system(size: 15 * metadataScale) }
        return usesPortraitHeaderSizing ? .system(size: 17) : Theme.Typography.secondary
    }
    /// Batch 4: the reference's artist line reads as white 0.36 over the
    /// darker header background (measured rendered RGB #ACABB0 over ~#7E).
    /// iPad/Mac keep 0.62.
    #if os(iOS) || os(tvOS)
    private var artistLinkOpacity: Double { UIDevice.current.userInterfaceIdiom == .phone ? 0.36 : 0.62 }
    #else
    private var artistLinkOpacity: Double { 0.62 }
    #endif

    var body: some View {
        Group {
            if metadataOnly {
                metadata(alignment: .center, textAlignment: .center)
                    .padding(.horizontal, 48)
            } else if actionsOnly {
                if let track = player.currentTrack {
                    HStack {
                        if ImunServerAPI.isConfigured { addToPlaylistButton }
                        favoriteButton(for: track)
                        Spacer()
                        NowPlayingTrackMoreMenu(track: track, onOpenDestination: onOpenDestination)
                    }
                }
            } else if usesArtworkPageSizing {
                artworkPageMetadata
            } else {
                HStack(spacing: Theme.Spacing.small) {
                    metadata(alignment: .leading, textAlignment: .leading)
                        .frame(width: metadataWidth, alignment: .leading)
                        .clipped()
                        .frame(maxWidth: .infinity, alignment: .leading)

                    trackActions
                }
            }
        }
        .sheet(item: $addToPlaylistTrack) { track in
            #if os(tvOS)
            Group {
                if ImunServerAPI.isConfigured { ImunPersonalLists(track: track) }
                else { AddToPlaylistSheet(track: track) }
            }
            .preferredColorScheme(.light)
            #else
            if ImunServerAPI.isConfigured { ImunPersonalLists(track: track) }
            else { AddToPlaylistSheet(track: track) }
            #endif
        }
    }

    @ViewBuilder
    private var trackActions: some View {
        if let track = player.currentTrack {
            if movesMoreToDeviceRow || ImunServerAPI.isConfigured {
                addToPlaylistButton
            }
            favoriteButton(for: track)
            if !movesMoreToDeviceRow || showsMoreBesideFavorite {
                NowPlayingTrackMoreMenu(track: track, onOpenDestination: onOpenDestination,
                                        buttonWidth: usesArtworkPageSizing ? 36 : 44)
            }
        }
    }

    /// Artwork page: the title and the add-to-playlist / favorite /
    /// more buttons share one row, vertically centered on each other.
    /// They used to sit beside the whole title+artist block, centered
    /// between the two lines. The row is as tall as the 44pt buttons,
    /// 8pt more than the 30pt title line, so the gap to the artist
    /// capsules drops from 10pt to 2pt: the block's total height, the
    /// artist row, and everything below stay exactly where they were,
    /// and the artwork above does not shrink.
    private var artworkPageMetadata: some View {
        VStack(alignment: .leading, spacing: 2) {
            HStack(spacing: 2) {
                Text(player.currentTrack?.name ?? "")
                    .font(titleFont)
                    .foregroundStyle(Theme.PlayerChrome.ink())
                    .lineLimit(1)
                    // Long titles shrink instead of truncating, so the
                    // full name stays visible beside the compact buttons.
                    .minimumScaleFactor(0.6)
                    .frame(width: metadataWidth, alignment: .leading)
                    .clipped()
                    .frame(maxWidth: .infinity, alignment: .leading)

                trackActions
            }
            .frame(height: 44)
            // Reserve the artist row even while the next track is
            // still loading: losing it for a beat grew the artwork
            // slot above, then the card shrank back.
            Group {
                if let track = player.currentTrack {
                    if artistCapsule {
                        artistCapsules(for: track)
                    } else {
                        NowPlayingTrackDestinationLinks(
                            track: track,
                            font: subtitleFont,
                            color: Theme.PlayerChrome.ink(artistLinkOpacity),
                            onOpenDestination: onOpenDestination
                        )
                    }
                }
            }
            .frame(height: 44, alignment: .leading)
        }
        .multilineTextAlignment(.leading)
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("immersiveTrackMetadata")
    }

    private func metadata(
        alignment: HorizontalAlignment,
        textAlignment: TextAlignment
    ) -> some View {
        VStack(alignment: alignment, spacing: usesArtworkPageSizing ? 10 : (usesPortraitHeaderSizing ? 2 : Theme.Spacing.tight)) {
            HStack(spacing: 6) {
                Text(player.currentTrack?.name ?? "")
                    .font(titleFont)
                    .foregroundStyle(Theme.PlayerChrome.ink())
                    .lineLimit(1)
            }
            if let track = player.currentTrack {
            if artistCapsule {
                artistCapsules(for: track)
            } else {
                NowPlayingTrackDestinationLinks(
                    track: track,
                    font: subtitleFont,
                    color: Theme.PlayerChrome.ink(artistLinkOpacity),
                    onOpenDestination: onOpenDestination
                )
            }
        }
        }
        .multilineTextAlignment(textAlignment)
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("immersiveTrackMetadata")
    }

    private func artistCapsules(for track: Track) -> some View {
        // Many-artist tracks overflowed the metadata column and
        // clipped the trailing capsules with no way to reach them.
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 8) {
                ForEach(track.artists) { artist in
                    if artist.id != 0 {
                        Button { onOpenDestination(.artist(artist.id)) } label: {
                            artistCapsuleLabel(artist.name)
                        }
                        .buttonStyle(.plain)
                        .tvFocusLift()
                        .accessibilityLabel("打开歌手：\(artist.name)")
                    } else {
                        artistCapsuleLabel(artist.name)
                    }
                }
            }
        }
    }

    private func artistCapsuleLabel(_ name: String) -> some View {
        Text(name)
            .font(.system(size: 15, weight: .medium))
            .foregroundStyle(Theme.PlayerChrome.ink(0.9))
            .padding(.horizontal, 14).padding(.vertical, 7)
            .background(Capsule().fill(Theme.PlayerChrome.fill(contrast == .increased ? 0.30 : 0.22)))
            .overlay(Capsule().stroke(Theme.PlayerChrome.stroke(contrast == .increased ? 0.5 : 0.3), lineWidth: 0.5))
            // 44pt hit height without growing the visible capsule.
            .frame(minHeight: 44)
            .contentShape(Rectangle())
    }

    private var addToPlaylistButton: some View {
        Button {
            if ImunServerAPI.isConfigured {
                if ImunServerAPI.shared.isLoggedIn { addToPlaylistTrack = player.currentTrack }
                else { ToastCenter.shared.show("请先登录 imun") }
            } else if let onAddToPlaylist { onAddToPlaylist() }
            else { addToPlaylistTrack = player.currentTrack }
        } label: {
            Image("PlaylistAdd")
                .renderingMode(.template)
                .resizable()
                .scaledToFit()
                .frame(width: 22, height: 22)
                .foregroundStyle(Theme.PlayerChrome.ink())
                .frame(width: usesArtworkPageSizing ? 36 : 44, height: 44)
                .background {
                    RoundedRectangle(cornerRadius: 10, style: .continuous)
                        .fill(Theme.PlayerChrome.fill((playlistPanelSelected || addToPlaylistTrack != nil) ? 0.16 : 0))
                        .padding(3)
                }
                .contentShape(Rectangle())
        }
        .buttonStyle(.pressable)
        .tvFocusLift()
        .accessibilityAddTraits((playlistPanelSelected || addToPlaylistTrack != nil) ? .isSelected : [])
        .accessibilityLabel("添加到歌单")
        .accessibilityIdentifier("iPadAddToPlaylistButton")
    }

    private func favoriteButton(for track: Track) -> some View {
        PlayerFavoriteButton(trackID: track.id, size: 22, side: usesArtworkPageSizing ? 36 : 44, tint: Theme.PlayerChrome.ink())
            .accessibilityIdentifier("immersiveFavoriteButton")
    }
}

struct NowPlayingTrackMoreMenu: View {
    @EnvironmentObject private var player: PlayerService
    let track: Track
    var tint: Color = Theme.PlayerChrome.ink(0.88)
    var accessibilityID = "immersiveMoreMenu"
    var showsLyricsAdjustment = true
    var showsPlaybackControls = false
    var showsPlaybackPanels = false
    var usesPortraitStyle = true
    var onAddToPlaylist: (() -> Void)? = nil
    var onOpenDestination: ((Destination) -> Void)? = nil
    /// Compact width on the phone artwork page so the title fits.
    var buttonWidth: CGFloat = 44
    @EnvironmentObject private var account: AccountStore
    #if os(iOS) || os(tvOS)
    @State private var showsEqualizer = false
    @State private var audioEffectsInitialTab: AudioEffectsTab = .effects
    #endif

    #if os(macOS)
    @EnvironmentObject private var settings: SettingsManager
    @State private var showsMorePopover = false
    #endif

    var body: some View {
        #if os(macOS)
        Button { showsMorePopover.toggle() } label: {
            moreButtonLabel
        }
        .buttonStyle(.pressable)
        .popover(isPresented: $showsMorePopover, arrowEdge: .bottom) {
            VStack(alignment: .leading, spacing: 8) {
                if showsPlaybackPanels {
                    Button {
                        player.activePanel = player.activePanel == .lyrics ? nil : .lyrics
                        showsMorePopover = false
                    } label: { Label("歌词", systemImage: "quote.bubble") }
                    Button {
                        settings.showDesktopLyrics.toggle()
                        showsMorePopover = false
                    } label: { Label("桌面歌词", systemImage: "inset.filled.bottomthird.square") }
                    Button {
                        player.activePanel = player.activePanel == .queue ? nil : .queue
                        showsMorePopover = false
                    } label: { Label("播放列表", systemImage: "list.bullet") }
                    .disabled(player.isFMMode)
                    Divider()
                }
                menuContents
            }
            .padding(12)
            .frame(width: 286)
            .buttonStyle(LyricsMoreMenuRowStyle())
            // Submenus reuse the row button style so they match the other rows.
            .menuStyle(.button)
            .menuIndicator(.hidden)
            .labelStyle(.titleAndIcon)
        }
        .accessibilityLabel("更多操作")
        .accessibilityIdentifier(accessibilityID)
        #else
        Menu {
            menuContents
        } label: {
            moreButtonLabel
        }
        .menuOrder(.fixed)
        .tint(Theme.PlayerChrome.ink())
        #if os(tvOS)
        .preferredColorScheme(.light)
        #else
        .preferredColorScheme(.dark)
        #endif
        .buttonStyle(.pressable)
        .tvFocusLift()
        #if os(tvOS)
        .frame(width: max(buttonWidth, 56), height: 56)
        #else
        .frame(width: buttonWidth, height: 44)
        #endif
        .contentShape(Rectangle())
        .accessibilityLabel("更多操作")
        .accessibilityIdentifier(accessibilityID)
        #if os(iOS) || os(tvOS)
        .sheet(isPresented: $showsEqualizer) {
            AudioEffectsView(initialTab: audioEffectsInitialTab)
        }
        #endif
        #endif
    }

    private var moreButtonLabel: some View {
        Image(systemName: "ellipsis")
            .font(usesPortraitStyle ? .title3.weight(.semibold) : .system(size: 22, weight: .medium))
            .foregroundStyle(usesPortraitStyle ? Theme.PlayerChrome.ink() : tint)
            .frame(width: usesPortraitStyle ? min(40, buttonWidth) : 44, height: usesPortraitStyle ? 40 : 44)
            .contentShape(Circle())
    }

    @ViewBuilder
    private var menuContents: some View {
        if usesPortraitStyle {
            portraitMenuContents
        } else {
            standardMenuContents
        }
    }

    @ViewBuilder
    private var portraitMenuContents: some View {
        if showsPlaybackControls {
            playbackControls
            Divider()
        }
        LyricsSourceMenu()
        if showsLyricsAdjustment {
            lyricsTimingControls
        }
        Divider()
        if track.album.id != 0 {
            let album = track.album
            Button { onOpenDestination?(.album(album.id)) } label: {
                Label(album.name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                      ? "前往专辑" : "前往专辑：" + album.name,
                      systemImage: "music.note.list")
            }
        }
        let navigableArtists = track.artists.filter {
            $0.id != 0 && !$0.name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
        }
        if !navigableArtists.isEmpty {
            Menu {
                ForEach(navigableArtists) { artist in
                    Button(artist.name) { onOpenDestination?(.artist(artist.id)) }
                }
            } label: { Label("前往歌手", systemImage: "music.mic") }
        }
        Divider()
        #if !os(tvOS)
        // ShareLink / the share sheet are unavailable on tvOS.
        if let url = track.musicShareURL {
            ShareLink(item: url) { Label("分享", systemImage: "square.and.arrow.up") }
        }
        #endif
        TrackDownloadActions(track: track, showsIcons: true)
        #if os(iOS) || os(tvOS)
        Divider()
        soundEffectMenuButton
        equalizerMenuButton
        #endif
    }

    #if os(iOS) || os(tvOS)
    private var soundEffectMenuButton: some View {
        Button {
            audioEffectsInitialTab = .effects
            showsEqualizer = true
        } label: {
            Label("音效", systemImage: "waveform")
        }
    }

    private var equalizerMenuButton: some View {
        Button {
            audioEffectsInitialTab = .equalizer
            showsEqualizer = true
        } label: {
            Label("均衡器", systemImage: "slider.vertical.3")
        }
    }
    #endif

    @ViewBuilder
    private var standardMenuContents: some View {
        if showsPlaybackControls {
            playbackControls
            Divider()
        }
        if let shareURL = track.musicShareURL {
            Button {
                Platform.copyToPasteboard(string: shareURL.absoluteString)
                ToastCenter.shared.show(String(localized: "链接已复制"))
                #if os(macOS)
                showsMorePopover = false
                #endif
            } label: {
                Label("复制链接", systemImage: "link")
            }
        }


        Divider()
        LyricsSourceMenu()
        if showsLyricsAdjustment {
            lyricsTimingControls
        }

        Divider()
        TrackDownloadActions(track: track, showsIcons: true)
        #if os(iOS) || os(tvOS)
        Divider()
        soundEffectMenuButton
        equalizerMenuButton
        #endif
    }

    @ViewBuilder
    private var playbackControls: some View {
        if player.isFMMode {
            Button { player.fmTrash() } label: {
                Label("不喜欢，换一首", systemImage: "trash")
            }
        } else {
            #if os(macOS)
            Button { player.cycleQueueOrder() } label: {
                Label(player.queueOrder.controlHelp, systemImage: player.queueOrder.symbolName)
            }
            #else
            Toggle(isOn: Binding(get: { player.shuffleEnabled }, set: { _ in player.toggleShuffle() })) {
                Label("随机播放", systemImage: "shuffle")
            }
            #endif
            Button { player.cycleRepeatMode() } label: {
                Label(player.repeatMode == .one ? "单曲循环" : (player.repeatMode == .off ? "循环关闭" : "列表循环"),
                      systemImage: player.repeatMode == .one ? "repeat.1" : "repeat")
            }
        }
        #if os(iOS) || os(tvOS)
        Button {
            player.activePanel = player.activePanel == .queue ? nil : .queue
        } label: {
            Label("播放列表", systemImage: "list.bullet")
        }
        .disabled(player.isFMMode)
        #endif
    }

    @ViewBuilder
    private var lyricsTimingControls: some View {
        #if os(iOS) || os(tvOS)
        if #available(iOS 16.4, tvOS 16.4, *) {
            lyricsTimingButtons.menuActionDismissBehavior(.disabled)
        } else {
            lyricsTimingButtons
        }
        #else
        VStack(alignment: .leading, spacing: 10) {
            Text("歌词时间调节")
                .font(.caption)
                .foregroundStyle(.secondary)
            HStack(spacing: 6) {
                timingButton("-0.2s", symbol: "arrow.left") {
                    player.adjustLyricsTiming(by: -2)
                }
                timingButton("还原", symbol: "arrow.counterclockwise") {
                    player.setLyricsTiming(steps: 0)
                }
                timingButton("+0.2s", symbol: "arrow.right") {
                    player.adjustLyricsTiming(by: 2)
                }
            }
        }
        .padding(.vertical, 4)
        .disabled(player.lyrics?.isEmpty != false || player.currentTrack?.id != track.id)
        #endif
    }

    #if os(macOS)
    private func timingButton(_ title: LocalizedStringKey, symbol: String, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            VStack(spacing: 7) {
                Image(systemName: symbol)
                    .font(.system(size: 21, weight: .medium))
                    .frame(height: 25)
                Text(title)
                    .font(.system(size: 11))
                    .lineLimit(1)
            }
            .frame(maxWidth: .infinity)
            .padding(.vertical, 10)
            .contentShape(RoundedRectangle(cornerRadius: 8))
        }
        .buttonStyle(.plain)
        .background(.primary.opacity(0.06), in: RoundedRectangle(cornerRadius: 8))
        .accessibilityLabel(title)
    }
    #endif

    #if os(iOS) || os(tvOS)
    private var lyricsTimingButtons: some View {
        ControlGroup {
            Button {
                player.adjustLyricsTiming(by: -2)
            } label: {
                lyricsTimingLabel("-0.2s", image: "LyricsTimingEarlier")
            }
            .accessibilityLabel("歌词快了，延后零点二秒")

            Button {
                player.setLyricsTiming(steps: 0)
            } label: {
                lyricsTimingLabel("还原", image: "LyricsTimingReset")
            }
            .accessibilityLabel("还原歌词时间")

            Button {
                player.adjustLyricsTiming(by: 2)
            } label: {
                lyricsTimingLabel("+0.2s", image: "LyricsTimingLater")
            }
            .accessibilityLabel("歌词慢了，提前零点二秒")
        }
        .disabled(player.lyrics?.isEmpty != false || player.currentTrack?.id != track.id)
    }

    private func lyricsTimingLabel(_ title: String, image: String) -> some View {
        Label {
            Text(title)
                .font(.system(size: 12))
        } icon: {
            Image(image)
                .renderingMode(.template)
                .resizable()
                .scaledToFit()
                .frame(width: 20, height: 20)
                .foregroundStyle(Theme.PlayerChrome.ink())
        }
    }
    #endif

}


#if os(macOS)
private struct LyricsMoreMenuRowStyle: ButtonStyle {
    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(.horizontal, 8)
            .padding(.vertical, 7)
            .contentShape(RoundedRectangle(cornerRadius: 6))
            .background(configuration.isPressed ? Color.primary.opacity(0.1) : .clear,
                        in: RoundedRectangle(cornerRadius: 6))
    }
}
#endif

// MARK: - Scrubber (white-on-dark variant)

struct NowPlayingScrubber: View {
    var showsRemainingTime = false
    var rowHeight: CGFloat = 44
    var trackHeight: CGFloat = NowPlayingSliderStyle.trackHeight
    var tint: Color = Theme.PlayerChrome.ink()
    var showsQualityControl = true
    var alignsWithTrackSummary = false
    @EnvironmentObject private var player: PlayerService
    @ObservedObject private var clock = PlayerService.shared.clock
    @ObservedObject private var windowVisibility = MainWindowVisibility.shared
    @Environment(\.scenePhase) private var scenePhase

    @State private var isDragging = false
    @State private var dragProgress: Double = 0
    @State private var dragDuration: TimeInterval = 0
    /// Occurrence identity, not just the song id: a duplicate copy
    /// starting mid-drag has the same id, and the seek landed on
    /// the new copy at the old copy's drag position.
    @State private var dragTrackKey: String?
    private var currentTrackKey: String? {
        player.currentTrack.map { "\($0.id)|\(player.currentIndex)" }
    }
    @State private var cancelledDuringGesture = false

    private var updatesContinuously: Bool {
        player.isPlaying && !player.isBuffering && !isDragging
            && windowVisibility.isVisible && scenePhase != .background
    }

    var body: some View {
        // Read the engine clock without publishing per-frame playback updates
        // to the rest of the player. 30 Hz moves the fill under a point per
        // step; display rate (120 Hz on ProMotion) re-rendered the dock and the
        // player every frame, stalling window and presentation animations.
        TimelineView(.animation(minimumInterval: 1.0 / 30, paused: !updatesContinuously)) { _ in
            let duration = isDragging ? dragDuration : player.duration
            let position = isDragging ? dragProgress : player.livePlaybackTime
            // Clamp elapsed to the track length too, not just the
            // fraction: the clock can run past the end between
            // tracks, and the label must not read past the total.
            let rawElapsed = position.isFinite ? position : clock.progress
            let elapsed = rawElapsed.isFinite
                ? min(max(rawElapsed, 0), duration.isFinite && duration > 0 ? duration : .infinity)
                : 0
            let fraction = duration.isFinite && duration > 0 ? min(elapsed / duration, 1) : 0
            scrubber(fraction: fraction, elapsed: elapsed)
        }
        .frame(height: rowHeight)
        // Keep quality controls outside the seek gesture's subtree.
        .overlay(alignment: .bottom) {
            if showsQualityControl {
                NowPlayingQualityControl()
                    #if os(tvOS)
                    .frame(width: 180, height: 36)
                    #else
                    .frame(width: 148, height: 24)
                    #endif
                    .contentShape(Rectangle())
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("nowPlayingProgress")
        .onChange(of: currentTrackKey) { _ in
            if isDragging {
                cancelledDuringGesture = true
                cancelScrubbing()
            }
        }
        .onDisappear { cancelScrubbing(); cancelledDuringGesture = false }
    }

    private func scrubber(fraction: Double, elapsed: TimeInterval) -> some View {
        GeometryReader { geo in
            VStack(spacing: 5) {
                // Each branch is complete: opening the HStack in one
                // #if and closing it in another is a parse error, so
                // the slider itself lives in progressSlider below.
                #if os(tvOS)
                HStack(spacing: 12) {
                    seekButton(systemImage: "gobackward.10", label: "快退 10 秒", delta: -10)
                    progressSlider(fraction: fraction, elapsed: elapsed)
                    seekButton(systemImage: "goforward.10", label: "快进 10 秒", delta: 10)
                }
                #else
                progressSlider(fraction: fraction, elapsed: elapsed)
                #endif

                if !alignsWithTrackSummary {
                    timeLabels(elapsed: elapsed,
                               duration: isDragging ? dragDuration : player.duration)
                }
            }
            .frame(width: geo.size.width, height: geo.size.height)
            .overlay {
                if alignsWithTrackSummary {
                    // Match the dock's 18pt title + 3pt gap above its 16pt artist line.
                    timeLabels(elapsed: elapsed,
                               duration: isDragging ? dragDuration : player.duration)
                        .offset(y: (18 + 3) / 2)
                }
            }
        }
    }

    private func progressSlider(fraction: Double, elapsed: TimeInterval) -> some View {
        PlayerSlider(fraction: fraction, fillColor: tint,
                     trackColor: tint.opacity(NowPlayingSliderStyle.trackOpacity),
                     trackHeight: trackHeight,
                     onChanged: { value in
            guard !cancelledDuringGesture else { return }
            if !isDragging {
                guard player.duration.isFinite, player.duration > 0 else { return }
                dragDuration = player.duration
                dragTrackKey = currentTrackKey
                isDragging = true
                player.isScrubbing = true
            }
            guard dragTrackKey == currentTrackKey else {
                cancelledDuringGesture = true
                cancelScrubbing()
                return
            }
            dragProgress = value * dragDuration
        }, onEnded: { value in
            if isDragging, dragTrackKey == currentTrackKey {
                player.seek(to: value * dragDuration)
            }
            cancelScrubbing()
            cancelledDuringGesture = false
        }, onCancelled: {
            cancelScrubbing()
            cancelledDuringGesture = false
        },
                     accessibilityLabelText: String(localized: "播放进度"),
                     accessibilityValueText: "\(Formatters.duration(elapsed)) / \(Formatters.duration(max(0, (isDragging ? dragDuration : player.duration).isFinite ? (isDragging ? dragDuration : player.duration) : 0)))",
                     accessibilityStep: player.duration.isFinite && player.duration > 0
                         ? min(0.25, 10 / player.duration) : 0.05)
        .frame(height: 24)
        // The dock title is centered 9.5pt above the summary's midpoint.
        .offset(y: alignsWithTrackSummary ? -(16 + 3) / 2 : 0)
    }

    private func timeLabels(elapsed: TimeInterval, duration: TimeInterval) -> some View {
        HStack {
            Text(Formatters.duration(elapsed))
                .accessibilityIdentifier("nowPlayingElapsedTime")
            Spacer()
            if showsRemainingTime {
                // The drag's captured duration, not the live one: a
                // measured-duration update mid-drag made the
                // remaining label jump against the thumb.
                Text("−" + Formatters.duration(max(0, duration - elapsed)))
                    .accessibilityIdentifier("nowPlayingRemainingTime")
            } else {
                Text(Formatters.duration(duration))
            }
        }
        #if os(tvOS)
        .font(.system(size: 17, weight: .medium).monospacedDigit())
        #else
        .font(Theme.Typography.caption.monospacedDigit())
        #endif
        .foregroundStyle(tint.opacity(0.55))
    }

    #if os(tvOS)
    /// The scrubber itself is drag-only; on tvOS seeking is a pair
    /// of focusable buttons flanking it.
    private func seekButton(systemImage: String, label: String, delta: TimeInterval) -> some View {
        Button {
            let duration = player.duration.isFinite && player.duration > 0
                ? player.duration : player.livePlaybackTime + delta
            player.seek(to: min(max(0, player.livePlaybackTime + delta), duration))
        } label: {
            Image(systemName: systemImage)
                .font(.system(size: 26, weight: .semibold))
                .foregroundStyle(tint)
                .frame(width: 56, height: 44)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .tvFocusLift()
        .accessibilityLabel(label)
    }
    #endif

    private func cancelScrubbing() {
        guard isDragging else { return }
        isDragging = false
        dragTrackKey = nil
        dragDuration = 0
        player.isScrubbing = false
    }


}

// MARK: - Mini lyrics (compact now-playing)


/// Shared by the iPad/iPhone detail controls and the desktop detail menu.
private struct LyricsSourceMenu: View {
    @EnvironmentObject private var player: PlayerService

    private var selectedSourceTitle: String {
        let mode = player.currentTrack.map { LyricsSource.saved(for: $0) } ?? .automatic
        if mode == .automatic && player.lyricsSourceLoading { return "自动优选中…" }
        guard let source = player.resolvedLyricsSource else { return "" }
        let wordTimed = player.lyrics?.lines.contains { ($0.words?.count ?? 0) > 1 } == true
        let format = player.lyrics?.isInstrumental == true ? "纯音乐" : (wordTimed ? "逐字歌词" : "逐行歌词")
        return "当前：\(source.title) · \(format)"
    }

    var body: some View {
        Menu {
            ForEach(LyricsSource.allCases) { source in
                Button {
                    Task { await player.selectLyricsSource(source) }
                } label: {
                    if source == player.lyricsSource {
                        Label(source.title, systemImage: "checkmark")
                    } else {
                        Text(source.title)
                    }
                }
            }
            if !selectedSourceTitle.isEmpty {
                Divider()
                Text(selectedSourceTitle)
            }
        } label: {
            Label(player.lyricsSourceLoading ? "歌词来源（加载中…）" : "歌词来源", systemImage: "quote.bubble")
        }
        .disabled(player.currentTrack == nil)
        .accessibilityIdentifier("lyricsSourceMenu")
    }
}

#if os(iOS) || os(tvOS)
private struct PortraitControlsHeightKey: PreferenceKey {
    static let defaultValue: CGFloat = 0
    static func reduce(value: inout CGFloat, nextValue: () -> CGFloat) {
        value = max(value, nextValue())
    }
}
#endif

enum NowPlayingContentPage: Equatable {
    case lyrics, queue, comments
    case playlist(Track)
}

private struct PlaylistPanelSelectedKey: EnvironmentKey {
    static let defaultValue = false
}

private extension EnvironmentValues {
    var playlistPanelSelected: Bool {
        get { self[PlaylistPanelSelectedKey.self] }
        set { self[PlaylistPanelSelectedKey.self] = newValue }
    }
}

#if os(macOS)
/// The player's top handle: click to close, or drag down to pull the player
/// away and release past the threshold to close it.
private struct DesktopPlayerHandle: View {
    let close: () -> Void
    @Environment(\.desktopNowPlayingDrag) private var drag
    @State private var isDragging = false
    @State private var isHovering = false

    var body: some View {
        Capsule().fill(Theme.PlayerChrome.fill(isDragging || isHovering ? 0.6 : 0.38))
            .frame(width: 44, height: NowPlayingSplitGeometry.handleHeight)
            .frame(width: 120, height: 24, alignment: .top)
            .contentShape(Rectangle())
            .animation(.easeOut(duration: 0.15), value: isDragging || isHovering)
            .onHover { isHovering = $0 }
            .gesture(
                // Global space: the surface moves under the pointer while dragging.
                DragGesture(minimumDistance: 0, coordinateSpace: .global)
                    .onChanged { value in
                        let moved = abs(value.translation.height) > 3 || abs(value.translation.width) > 3
                        guard isDragging || moved else { return }
                        isDragging = true
                        drag?.changed(value.translation.height)
                    }
                    .onEnded { value in
                        guard isDragging else {
                            close()
                            return
                        }
                        isDragging = false
                        let shouldClose = drag?.ended(value.translation.height,
                                                      value.predictedEndTranslation.height) ?? false
                        if shouldClose { close() }
                    }
            )
            .accessibilityElement()
            .accessibilityLabel("收起播放页")
            .accessibilityHint("向下拖动或点按以收起")
            .accessibilityAddTraits(.isButton)
            .accessibilityAction { close() }
    }
}
#endif
