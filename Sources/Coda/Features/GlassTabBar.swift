import SwiftUI

enum IOSTab: Hashable {
    case home, search, library
}

extension IOSTab {
    /// Bottom navigation order shared by iPhone and compact windows.
    static let barItems: [GlassTabBar.Item] = [
        .init(tab: .home, title: "推荐", icon: "house"),
        .init(tab: .search, title: "探索", icon: "magnifyingglass"),
        .init(tab: .library, title: "我的", icon: "person.crop.circle"),
    ]
}

private struct CompactWindowLayoutKey: EnvironmentKey {
    static let defaultValue = false
}

extension EnvironmentValues {
    var compactWindowLayout: Bool {
        get { self[CompactWindowLayoutKey.self] }
        set { self[CompactWindowLayoutKey.self] = newValue }
    }
}

/// The phone presentation is shared by iPhone and every compact app window.
struct PhonePageLayout: DynamicProperty {
    var contentInset: CGFloat { isEnabled ? Theme.Spacing.phonePage : TVLayout.contentInset }
    @Environment(\.compactWindowLayout) private var compactWindowLayout
    var isEnabled: Bool {
        #if os(iOS) || os(tvOS)
        UIDevice.current.userInterfaceIdiom == .phone || compactWindowLayout
        #else
        compactWindowLayout
        #endif
    }
}

enum WindowLayout {
    static let compactWidth: CGFloat = 760
    #if os(macOS)
    // Playback needs more room for two columns than browsing with a sidebar.
    static let singleColumnPlayerWidth: CGFloat = 1180
    #endif
    static let minimumWidth: CGFloat = 360
}


/// The navigation capsule stays fully expanded; every tab, search included,
/// is a regular item in it.
struct GlassTabBar: View {
    struct Item: Identifiable {
        let tab: IOSTab
        let title: LocalizedStringKey
        let icon: String
        var id: IOSTab { tab }
    }

    let items: [Item]
    @Binding var selection: IOSTab
    var onReselect: (IOSTab) -> Void = { _ in }

    @Environment(\.colorScheme) private var colorScheme
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    /// Finger x (in content space) while actively dragging the pill; nil at rest.
    @State private var dragX: CGFloat?
    @State private var isDragging = false
    /// When a pill drag last ended: the button under the finger
    /// can still fire on release, and a drag that stayed inside
    /// the selected tab read as a reselect (pop-to-root).
    @State private var lastDragEnd: Date?
    /// Selection when the pill was lifted: the drag live-switches
    /// tabs as the finger crosses them, so a system-cancelled
    /// drag (call, sheet) left the app on a tab the finger only
    /// passed over. Cancellation reverts to this.
    @State private var dragStartTab: IOSTab?
    /// Resets itself when the system cancels the drag (call,
    /// sheet, gesture arbitration), where `onEnded` never fires:
    /// without it the pill stayed parked at the finger position.
    @GestureState private var dragIsActive = false

    private let innerInset: CGFloat = 4
    private let contentHeight: CGFloat = 56
    private var settle: Animation {
        reduceMotion ? .easeOut(duration: 0.15) : .spring(response: 0.35, dampingFraction: 0.82)
    }

    var body: some View {
        GeometryReader { geo in
            let count = max(items.count, 1)
            let cellW = max(geo.size.width, 1) / CGFloat(count)
            let selectedIndex = items.firstIndex { $0.tab == selection } ?? 0
            let restX = cellW * (CGFloat(selectedIndex) + 0.5)
            let pillX = isDragging
                ? min(max(dragX ?? restX, cellW / 2), geo.size.width - cellW / 2)
                : restX

            ZStack(alignment: .leading) {
                selectionPill
                    .frame(width: cellW - 8, height: contentHeight)
                    .position(x: pillX, y: geo.size.height / 2)

                ForEach(Array(items.enumerated()), id: \.element.id) { index, item in
                    Button {
                        if selection == item.tab {
                            if let lastDragEnd,
                               Date().timeIntervalSince(lastDragEnd) < 0.35 { return }
                            onReselect(item.tab)
                        }
                        else { withAnimation(settle) { selection = item.tab } }
                    } label: {
                        itemLabel(item)
                    }
                    .buttonStyle(.plain)
                    .tvFocusLift()
                    .accessibilityLabel(item.title)
                    .accessibilityValue(selection == item.tab ? "已选中" : "")
                    .accessibilityAddTraits(selection == item.tab ? .isSelected : [])
                    .frame(width: cellW, height: contentHeight)
                    .position(x: cellW * (CGFloat(index) + 0.5), y: contentHeight / 2)
                }
            }
            .contentShape(Rectangle())
            #if !os(tvOS)
            .tvSimultaneousDrag(dragGesture(cellW: cellW, count: count))
            #endif
            .onDisappear {
                // A drag interrupted by navigation left the pill
                // parked at the finger position on return.
                isDragging = false
                dragX = nil
                dragStartTab = nil
            }
            .onChange(of: dragIsActive) { active in
                guard !active else { return }
                // A normal release clears drag state in `onEnded`
                // first; only a cancelled drag reaches here still
                // dragging. Defer a turn so a fresh drag starting
                // immediately is not cleared by this reset.
                DispatchQueue.main.async {
                    guard !dragIsActive, isDragging else { return }
                    isDragging = false
                    dragX = nil
                    if let dragStartTab { selection = dragStartTab }
                    dragStartTab = nil
                }
            }
        }
        .tvFocusSection()
        .frame(height: contentHeight)
        .padding(innerInset)
        .blocksTouchPassThrough(in: Capsule())
        .modifier(LegacyTabSurface())
    }

    private func itemLabel(_ item: GlassTabBar.Item) -> some View {
        let isSelected = selection == item.tab
        return VStack(spacing: 3) {
            Image(systemName: item.icon)
                .font(.system(size: 23, weight: .semibold))
                .symbolVariant(.fill)
            Text(item.title)
                .font(.caption2.weight(.semibold))
                .lineLimit(1).minimumScaleFactor(0.8)
        }
        .foregroundStyle(isSelected
                         ? AnyShapeStyle(Theme.accent)
                         : AnyShapeStyle(Color.primary.opacity(0.62)))
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .contentShape(Rectangle())
    }

    /// The sliding indicator — a bar-height capsule with Telegram's faint tint.
    private var selectionPill: some View {
        Capsule(style: .continuous)
            .fill(colorScheme == .dark
                  ? Color.white.opacity(0.10)
                  : Color.black.opacity(0.075))
    }

    private func index(for x: CGFloat, cellW: CGFloat, count: Int) -> Int {
        guard count > 0, cellW > 0, x.isFinite else { return 0 }
        return min(max(Int(x / cellW), 0), count - 1)
    }

    #if !os(tvOS)
    private func dragGesture(cellW: CGFloat, count: Int) -> some Gesture {
        DragGesture(minimumDistance: 8)
            .updating($dragIsActive) { _, active, _ in active = true }
            .onChanged { value in
                // Wait for a clear horizontal intent before "lifting" the pill,
                // so a plain tap slides rather than teleporting to the finger.
                guard abs(value.translation.width) > abs(value.translation.height), !items.isEmpty else { return }
                if !isDragging && abs(value.translation.width) < 8 { return }
                if !isDragging { dragStartTab = selection }
                isDragging = true
                dragX = value.location.x
                let tab = items[index(for: value.location.x, cellW: cellW, count: count)].tab
                if tab != selection { selection = tab }   // live switch, pill tracks finger
            }
            .onEnded { value in
                // Always clear drag state: a gesture that lifted
                // the pill then ended outside the horizontal-intent
                // path left isDragging set and the pill parked at
                // the finger until the bar disappeared.
                guard isDragging, !items.isEmpty else {
                    isDragging = false
                    dragX = nil
                    dragStartTab = nil
                    return
                }
                lastDragEnd = Date()
                dragStartTab = nil
                let tab = items[index(for: value.location.x, cellW: cellW, count: count)].tab
                withAnimation(settle) { selection = tab; dragX = nil; isDragging = false }
            }
    }
    #endif
}

/// Shared floating glass material for the tab capsule.
struct LegacyTabSurface: ViewModifier {
    func body(content: Content) -> some View {
        content.modifier(FloatingGlassSurface(shape: Capsule()))
    }
}

/// Renders mini-player content inside either a system-owned tab accessory or
/// the material-backed compatibility overlay used before iOS 26.
///
/// Do not add a background for `bottomAccessory` or `inlineAccessory`: the
/// tab view owns their Liquid Glass surface and adding another material creates
/// a visibly nested card.
struct IOSMiniPlayerBar: View {
    enum Presentation {
        case bottomAccessory
        case inlineAccessory
        case legacyOverlay
        case compactOverlay

        var isInline: Bool { self == .inlineAccessory || self == .compactOverlay }
        var drawsBackground: Bool { self == .legacyOverlay || self == .compactOverlay }
    }

    @EnvironmentObject private var player: PlayerService
    let presentation: Presentation

    var body: some View {
        playerBarSurface
            #if !os(tvOS)
            .tvSimultaneousDrag(expandGesture)
            #endif
    }

    @ViewBuilder
    private var playerBarSurface: some View {
        if presentation.drawsBackground {
            content
                .blocksTouchPassThrough(in: Capsule())
                .modifier(FloatingGlassSurface(shape: Capsule()))
        } else {
            content
        }
    }

    // Cover, type, control sizes and spacing follow MeloX's iOS mini player.
    private var content: some View {
        HStack(spacing: presentation.isInline ? 8 : 10) {
            Button(action: showNowPlaying) {
                trackSummary
            }
            .buttonStyle(.plain)
            .tvFocusLift()
            .accessibilityLabel(nowPlayingAccessibilityLabel)
            .accessibilityHint("打开正在播放")

            if !presentation.isInline {
                PlayerTransportButton(icon: "backward.fill", label: "上一首", size: controlIconSize,
                                      width: controlSize, tint: PlayerControlAppearance.barTint, height: controlSize, disabled: player.isFMMode,
                                      action: player.previous)
                    .transition(presentation.drawsBackground ? .identity : .opacity)
            }

            PlayerPlayPauseButton(isPlaying: player.isPlaying, isLoading: player.showsPlaybackLoading,
                                  size: controlIconSize, width: controlSize, tint: PlayerControlAppearance.barTint,
                                  height: controlSize, action: player.togglePlayPause)

            if !presentation.isInline {
                PlayerTransportButton(icon: "forward.fill", label: "下一首", size: controlIconSize,
                                      width: controlSize, tint: PlayerControlAppearance.barTint, height: controlSize, action: player.next)
                    .transition(presentation.drawsBackground ? .identity : .opacity)
            }
        }
        .padding(.horizontal, presentation.isInline ? 8 : 12)
        .padding(.vertical, presentation.isInline ? 3 : 6)
        .frame(maxWidth: .infinity)
    }

    private var trackSummary: some View {
        HStack(spacing: presentation.isInline ? 8 : 10) {
            CachedAsyncImage(url: player.currentTrack?.album.picUrl?.resizedImageURL(128))
                .frame(
                    width: artworkSize,
                    height: artworkSize
                )
                .clipShape(RoundedRectangle(cornerRadius: Theme.Radius.small, style: .continuous))
                .shadow(color: .black.opacity(0.15), radius: 4, y: 1)

            VStack(alignment: .leading, spacing: 1) {
                Text(player.currentTrack?.name ?? String(localized: "未在播放"))
                    .font(.subheadline.weight(.semibold))
                    .foregroundStyle(.primary)
                    .lineLimit(1)

                // The compact inline accessory has room for the title only.
                if !presentation.isInline {
                    Text(player.currentTrack?.artistNames ?? "imun")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .contentShape(Rectangle())
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private var artworkSize: CGFloat {
        presentation.isInline ? 30 : 40
    }

    /// 44pt hit area outside the height-constrained inline
    /// accessory (36pt there, where the system owns the height),
    /// with a `.title3`-sized (20pt) symbol.
    private var controlSize: CGFloat { presentation.isInline ? 36 : 44 }
    private let controlIconSize: CGFloat = 20

    private var nowPlayingAccessibilityLabel: String {
        let title = player.currentTrack?.name ?? String(localized: "正在播放")
        guard let artist = player.currentTrack?.artistNames, !artist.isEmpty else {
            return title
        }
        return "\(title)，\(artist)"
    }

    #if !os(tvOS)
    private var expandGesture: some Gesture {
        DragGesture(minimumDistance: 8)
            .onEnded { value in
                // Vertical-dominant only: a mostly-horizontal drag
                // across the bar that drifts up used to expand.
                guard abs(value.translation.height) > abs(value.translation.width) else { return }
                #if os(iOS) || os(tvOS)
                guard NowPlayingPresentationMetrics.shouldExpandFromMiniPlayer(
                    translation: value.translation.height,
                    predictedTranslation: value.predictedEndTranslation.height
                ) else { return }
                #else
                guard value.translation.height < -24
                    || (value.translation.height < 0
                        && value.predictedEndTranslation.height < -60) else { return }
                #endif
                showNowPlaying()
            }
    }
    #endif

    private func showNowPlaying() {
        // The bar stays visible while idle; there is no player page to open yet.
        guard player.hasCurrentTrack else { return }
        #if os(iOS) || os(tvOS)
        if #available(iOS 18.0, *) {
            player.showNowPlaying = true
        } else {
            withAnimation(NowPlayingPresentationMetrics.presentationAnimation) {
                player.showNowPlaying = true
            }
        }
        #else
        withAnimation(AppAnimation.smooth) { player.showNowPlaying = true }
        #endif
    }
}

extension View {
    /// Touch-drag gestures (tab pill slide, mini-player swipe-up) are
    /// disabled on tvOS: the remote's touch surface drives focus, and
    /// a competing drag recognizer steals directional swipes.
    @ViewBuilder
    func tvSimultaneousDrag<G: Gesture>(_ gesture: G) -> some View {
        #if os(tvOS)
        self
        #else
        simultaneousGesture(gesture)
        #endif
    }
}
