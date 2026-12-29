import SwiftUI

/// Design tokens: color, radius, spacing, layout metrics.
enum Theme {
    /// Monochrome ink accent: near-black on light, near-white on
    /// dark. Colour comes from artwork, not chrome.
    static let accent: Color = {
        #if os(iOS) || os(tvOS)
        Color(uiColor: UIColor { traits in
            traits.userInterfaceStyle == .dark
                ? UIColor(red: 0.95, green: 0.95, blue: 0.95, alpha: 1)
                : UIColor(red: 0.10, green: 0.10, blue: 0.11, alpha: 1)
        })
        #else
        Color(nsColor: NSColor(name: nil) { appearance in
            appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
                ? NSColor(red: 0.95, green: 0.95, blue: 0.95, alpha: 1)
                : NSColor(red: 0.10, green: 0.10, blue: 0.11, alpha: 1)
        })
        #endif
    }()
    /// Filled-surface ink (selected tiles, gradient buttons): stays
    /// dark in both schemes so white labels keep contrast.
    static let accentDeep = Color(red: 0.10, green: 0.10, blue: 0.11)

    /// The one semantic colour left in the monochrome chrome:
    /// errors and destructive emphasis. Everything else is ink.
    static let danger = Color.red

    /// Shared translucent surface for the iPad navigation and playback bars.
    static let barMaterial: Material = .regular

    enum LikedMusic {
        /// Page canvas is the warm monochrome paper everywhere.
        static func background(_ scheme: ColorScheme) -> Color {
            Mono.background(scheme)
        }
        static func groupedBackground(_ scheme: ColorScheme) -> Color {
            scheme == .dark ? Color(white: 0.063) : Color(red: 0.945, green: 0.937, blue: 0.922)
        }
        static func surface(_ scheme: ColorScheme) -> Color {
            Mono.surface(scheme)
        }
        static func selection(_ scheme: ColorScheme) -> Color {
            scheme == .dark ? Color(white: 0.20) : Color(white: 0.93)
        }
        static func accent(_ scheme: ColorScheme) -> Color {
            scheme == .dark ? Color(white: 0.95) : Color(red: 0.10, green: 0.10, blue: 0.11)
        }
        static let cover = Color(red: 0.43, green: 0.43, blue: 0.45)
    }

    static let accentGradient = LinearGradient(
        colors: [Color(red: 0.23, green: 0.23, blue: 0.25), accentDeep],
        startPoint: .topLeading, endPoint: .bottomTrailing
    )

    /// Warm monochrome surfaces: the whole app's canvas, ink and
    /// hairlines. Colour comes from artwork only.
    enum Mono {
        static func background(_ scheme: ColorScheme) -> Color {
            scheme == .dark ? Color(red: 0.07, green: 0.07, blue: 0.07)
                            : Color(red: 0.969, green: 0.961, blue: 0.949)
        }
        /// Card/row surface sitting on the paper background.
        static func surface(_ scheme: ColorScheme) -> Color {
            scheme == .dark ? Color(red: 0.11, green: 0.11, blue: 0.11)
                            : Color(red: 0.992, green: 0.988, blue: 0.976)
        }
        /// Quiet warm fill for tiles, search fields and chips.
        static func fill(_ scheme: ColorScheme) -> Color {
            scheme == .dark ? Color.white.opacity(0.08) : Color.black.opacity(0.05)
        }
        static func hairline(_ scheme: ColorScheme) -> Color {
            scheme == .dark ? Color.white.opacity(0.14) : Color.black.opacity(0.10)
        }
        static func placeholder(_ scheme: ColorScheme) -> Color {
            scheme == .dark ? Color(white: 0.22) : Color(red: 0.85, green: 0.83, blue: 0.80)
        }
    }

    /// Now-playing chrome colours. iOS/macOS keep the white-on-artwork
    /// system; tvOS sits on the warm paper backdrop (fluid artwork under
    /// a warm-white veil), so the same roles resolve to ink. Call sites
    /// pass the opacity they used for white; the tvOS mapping re-weights
    /// fills/strokes so ink does not read heavier than white did.
    enum PlayerChrome {
        /// Text/icons/tint.
        static func ink(_ opacity: Double = 1) -> Color {
            #if os(tvOS)
            // Secondary ink needs a floor on the veiled backdrop:
            // white 0.25/0.55 would land at ~1.6/~3.2 contrast.
            Theme.accentDeep.opacity(opacity >= 1 ? 1 : opacity <= 0 ? 0 : 0.35 + 0.65 * opacity)
            #else
            Color.white.opacity(opacity)
            #endif
        }
        /// PlatformColor twin of `ink()` for Core Text call sites
        /// (RubyAttributedString.Style), which cannot take SwiftUI Color.
        static var platformInk: PlatformColor {
            #if os(tvOS)
            PlatformColor(red: 0.10, green: 0.10, blue: 0.11, alpha: 1)
            #else
            PlatformColor.white
            #endif
        }
        /// Capsule/chip/panel fills behind ink.
        static func fill(_ opacity: Double) -> Color {
            #if os(tvOS)
            Theme.accentDeep.opacity(opacity * 0.45)
            #else
            Color.white.opacity(opacity)
            #endif
        }
        /// Hairline strokes around chips.
        static func stroke(_ opacity: Double) -> Color {
            #if os(tvOS)
            Theme.accentDeep.opacity(opacity * 0.6)
            #else
            Color.white.opacity(opacity)
            #endif
        }
        /// Lyric glow / pressed-row wash.
        static func glow(_ opacity: Double) -> Color {
            #if os(tvOS)
            Theme.accentDeep.opacity(opacity * 0.5)
            #else
            Color.white.opacity(opacity)
            #endif
        }
        /// Warm veil over the fluid artwork backdrop (tvOS only;
        /// clear elsewhere so iOS keeps the full-bleed artwork).
        /// Unsung karaoke ink floor; ink on warm paper needs more
        /// than white on artwork did.
        static var karaokeFloor: Double {
            #if os(tvOS)
            0.42
            #else
            0.28
            #endif
        }
        static var backdropVeil: Color {
            #if os(tvOS)
            Mono.background(.light).opacity(0.72)
            #else
            Color.clear
            #endif
        }
    }

    enum Radius {
        static let badge: CGFloat = 4
        static let small: CGFloat = 6
        static let standard: CGFloat = 8
        static let large: CGFloat = 12
        /// Playlist and album covers, matching the home radar cards.
        static let cover: CGFloat = 22
        static let panel: CGFloat = 20
    }

    /// Shared spacing rhythm. Safe-area clearance and optical corrections live
    /// with their owning component rather than being rounded to this scale.
    enum Spacing {
        static let micro: CGFloat = 2
        static let tight: CGFloat = 4
        static let small: CGFloat = 8
        static let control: CGFloat = 12
        static let component: CGFloat = 16
        /// Space within a composed component, independent of page section rhythm.
        static let group: CGFloat = 24
        static let phonePage: CGFloat = 20
        static let page: CGFloat = 24
        static let section: CGFloat = 20
        static let largeSection: CGFloat = 24
        static let discoverySection: CGFloat = 32
    }

    /// iOS follows Dynamic Type; desktop keeps a denser reading rhythm.
    /// Symbol sizes and lyric typography are intentionally separate roles.
    enum Typography {
        #if os(iOS) || os(tvOS)
        static let pageTitle: Font = .largeTitle.bold()
        static let sectionTitle: Font = .title2.weight(.semibold)
        static let detailTitle: Font = .title2.bold()
        static let cardTitle: Font = .headline
        static let body: Font = .body
        static let trackTitle: Font = .body.weight(.medium)
        static let secondary: Font = .subheadline
        static let caption: Font = .footnote
        static let badge: Font = .caption2.weight(.medium)
        #else
        static let pageTitle: Font = .system(size: 28, weight: .bold)
        static let sectionTitle: Font = .system(size: 22, weight: .semibold)
        static let detailTitle: Font = .system(size: 22, weight: .bold)
        static let cardTitle: Font = .system(size: 15, weight: .semibold)
        static let body: Font = .system(size: 13)
        static let trackTitle: Font = .system(size: 13, weight: .medium)
        static let secondary: Font = .system(size: 12)
        static let caption: Font = .system(size: 11)
        static let badge: Font = .system(size: 10, weight: .medium)
        #endif
    }

    enum Layout {
        static var contentInset: CGFloat {
            #if os(tvOS)
            // One left edge for every TV page: 48 inside the safe
            // area, matching TVLayout.contentInset and the shell's
            // top bar / player bar.
            48
            #elseif os(iOS)
            UIDevice.current.userInterfaceIdiom == .phone ? Spacing.phonePage : Spacing.page
            #else
            Spacing.page
            #endif
        }
        static let dividedColumnSpacing: CGFloat = 32
        static let emptyStateInset: CGFloat = 40
        static let controlHeight: CGFloat = 44
        static let detailActionHeight: CGFloat = 56
        static let trackRowHeight: CGFloat = 64
        static let trackArtworkSize: CGFloat = 48
        static let trackRowHorizontalInset = Spacing.control
        /// Align row content, including its internal inset, to the page edge.
        static var trackListInset: CGFloat { contentInset - trackRowHorizontalInset }
        /// Home song shelves use one column width on Mac, iPad and iPhone:
        /// the width of a 393pt-wide iPhone's column (393 − 2×8 − 20pt peek).
        static let homeSongColumnWidth: CGFloat = 357
        /// Cover cards everywhere match the home radar cards.
        static let cardSize: CGFloat = 178
        static func fittedShelfCardSize(availableWidth: CGFloat, leadingInset: CGFloat, spacing: CGFloat = 16) -> CGFloat {
            let usableWidth = availableWidth - leadingInset - spacing
            // A zero-width proposal while the split view is resizing still needs one 1pt card.
            let visibleCount = max(1, Int(ceil((usableWidth + spacing) / (cardSize + spacing))))
            return max(1, (usableWidth - CGFloat(visibleCount - 1) * spacing) / CGFloat(visibleCount))
        }
        /// Row height for a shelf of cover cards: artwork, then up to two lines
        /// of title and one of subtitle.
        static let coverShelfHeight: CGFloat = cardSize + 96
        static let sidebarWidth: CGFloat = 332
        static let playerBarHeight: CGFloat = 64
        static let playerBarHorizontalMargin: CGFloat = 16
        static let playerBarProgressMinimumWidth: CGFloat = 720
        /// Gap between the floating player bar and the window's bottom edge.
        /// Must match the bar's own `.padding(.bottom,)` in PlayerBar.
        static let playerBarBottomMargin: CGFloat = 10
        /// Bottom inset pages need so scrolled content clears the floating bar.
        static var playerChromeClearance: CGFloat { playerBarHeight + playerBarBottomMargin }
        /// Extra breathing margin for scrollable content clearing chrome.
        static let scrollBreathingMargin: CGFloat = 8

        #if os(iOS) || os(tvOS)
        /// Shared dimensions for the floating iPad playback surface.
        static let iPadPlayerBarHeight = playerBarHeight
        static let iPadPlayerBarHorizontalMargin = playerBarHorizontalMargin
        static let iPadPlayerBarBottomMargin = playerBarBottomMargin
        static let iPadChromeCornerRadius: CGFloat = 26
        static var iPadPlayerChromeClearance: CGFloat {
            iPadPlayerBarHeight + iPadPlayerBarBottomMargin
        }

        #endif

        enum FloatingChrome {
            /// Total height of GlassTabBar: 56pt content + 2 * 4pt inset.
            static let tabBarHeight: CGFloat = 64
            /// Total height of legacy mini player bar: 44pt button + 2 * 4pt vertical padding.
            static let miniPlayerHeight: CGFloat = 52
            static let horizontalMargin: CGFloat = 12
            /// Spacing between mini player and tab bar in customTabInterface.
            static let barSpacing: CGFloat = 8
            /// Bottom padding under the tab bar.
            static let bottomMargin: CGFloat = 6
            /// Breathing margin ensuring content clears above the floating bars.
            static let extraPadding: CGFloat = 12

            /// Clearance needed when only the tab bar is visible.
            static var tabBarClearance: CGFloat {
                tabBarHeight + bottomMargin + extraPadding
            }

            /// Clearance needed when both mini player and tab bar are visible.
            static var fullChromeClearance: CGFloat {
                miniPlayerHeight + barSpacing + tabBarHeight + bottomMargin + extraPadding
            }
        }
        static let minWindowHeight: CGFloat = 640
        static let defaultWindowWidth: CGFloat = 1200
        static let defaultWindowHeight: CGFloat = 780
    }
}

/// Motion tokens (mirrors kaset's `AppAnimation`).
enum AppAnimation {
    static let quick = Animation.easeOut(duration: 0.15)
    static let standard = Animation.easeInOut(duration: 0.25)
    static let smooth = Animation.easeInOut(duration: 0.35)
    static let spring = Animation.spring(response: 0.35, dampingFraction: 0.7)
    static let bouncy = Animation.spring(response: 0.4, dampingFraction: 0.6)
    static let snappy = Animation.spring(response: 0.25, dampingFraction: 0.8)

    static let staggerDelay = 0.04
    static let maxStaggerDelay = 0.4

    static func stagger(for index: Int) -> Double {
        min(Double(index) * staggerDelay, maxStaggerDelay)
    }
}

extension View {
    /// `scrollClipDisabled` is iOS 17 / macOS 14; older systems clip normally.
    @ViewBuilder
    func compatScrollClipDisabled() -> some View {
        if #available(iOS 17.0, macOS 14.0, tvOS 17.0, *) { scrollClipDisabled() } else { self }
    }

    /// Hides the toolbar background; `toolbarBackgroundVisibility` is
    /// macOS 15+/iOS 18+, so iOS 17 falls back to `toolbarBackground`.
    @ViewBuilder
    func compatHiddenToolbarBackground() -> some View {
        #if os(macOS)
        toolbarBackgroundVisibility(.hidden, for: .automatic)
        #elseif os(tvOS)
        // No navigation-bar toolbar placement to fall back to on
        // tvOS before 18; leave the system background there.
        if #available(tvOS 18.0, *) {
            toolbarBackgroundVisibility(.hidden, for: .automatic)
        } else {
            self
        }
        #else
        if #available(iOS 18.0, *) {
            toolbarBackgroundVisibility(.hidden, for: .automatic)
        } else {
            toolbarBackground(.hidden, for: .navigationBar)
        }
        #endif
    }

    /// Warm monochrome page canvas + matching navigation-bar colour.
    func monoPageBackground() -> some View {
        modifier(MonoPageBackground())
    }

    /// Native glass on new systems, with the same fallback recipe across devices.
    func compatGlass(interactive: Bool = false, in shape: some Shape) -> some View {
        modifier(CompatibleGlassSurface(shape: shape, interactive: interactive))
    }
}

private struct CompatibleGlassSurface<S: Shape>: ViewModifier {
    let shape: S
    let interactive: Bool
    @Environment(\.accessibilityReduceTransparency) private var reduceTransparency
    @Environment(\.colorScheme) private var colorScheme

    @ViewBuilder
    func body(content: Content) -> some View {
        if reduceTransparency {
            // Mono paper, not system white/black: a system fill
            // seams against every page's warm canvas.
            content.background(Theme.Mono.background(colorScheme), in: shape)
        } else {
            nativeOrLegacy(content)
        }
    }

    @ViewBuilder
    private func nativeOrLegacy(_ content: Content) -> some View {
        #if compiler(<6.2)
        content.modifier(LegacyGlassSurface(shape: shape, interactive: interactive))
        #elseif os(macOS)
        if #available(macOS 26.0, *) {
            content.glassEffect(interactive ? .regular.interactive() : .regular, in: shape)
        } else {
            content.modifier(LegacyGlassSurface(shape: shape, interactive: interactive))
        }
        #elseif os(iOS) || os(tvOS)
        if #available(iOS 26.0, tvOS 26.0, *) {
            content.glassEffect(interactive ? .regular.interactive() : .regular, in: shape)
        } else {
            content.modifier(LegacyGlassSurface(shape: shape, interactive: interactive))
        }
        #else
        content.modifier(LegacyGlassSurface(shape: shape, interactive: interactive))
        #endif
    }
}


private struct MonoPageBackground: ViewModifier {
    @Environment(\.colorScheme) private var colorScheme
    func body(content: Content) -> some View {
        content
            .background(Theme.Mono.background(colorScheme))
            .preference(key: AppPageBackgroundKey.self,
                        value: Theme.Mono.background(colorScheme))
    }
}
