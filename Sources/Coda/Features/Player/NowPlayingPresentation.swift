import SwiftUI

#if os(iOS)
/// Shared geometry and interaction constants for the iPhone Now Playing
/// presentation. Keeping these values together makes the relationship between
/// the drag indicator and the track header explicit and regression-testable.
enum NowPlayingPresentationMetrics {
    static let indicatorTopSpacing: CGFloat = 8
    static let indicatorWidth: CGFloat = 60
    static let indicatorHeight: CGFloat = 5
    static let indicatorHitWidth: CGFloat = 180
    static let indicatorHitHeight: CGFloat = 44

    static let dismissDistance: CGFloat = 110
    static let dismissPrediction: CGFloat = 190
    static let miniPlayerExpandDistance: CGFloat = 28
    static let miniPlayerExpandPrediction: CGFloat = 72
    // A full-height spring overshoots above its final position and briefly
    // exposes the browsing page below the player's bottom edge. Keep the
    // entrance monotonic so the backdrop always covers that edge as it settles.
    static let presentationAnimation = Animation.timingCurve(
        0.16, 1, 0.3, 1,
        duration: 0.52
    )

    static func shouldDismiss(
        translation: CGFloat,
        predictedTranslation: CGFloat
    ) -> Bool {
        // The prediction only counts when the drag itself is
        // already heading that way: a drag ending above its start
        // with a downward flick velocity predicted past the bound
        // and dismissed against the finger's net movement.
        translation > dismissDistance
            || (translation > 0 && predictedTranslation > dismissPrediction)
    }

    static func shouldExpandFromMiniPlayer(
        translation: CGFloat,
        predictedTranslation: CGFloat
    ) -> Bool {
        translation < -miniPlayerExpandDistance
            || (translation < 0 && predictedTranslation < -miniPlayerExpandPrediction)
    }

    /// The system can briefly report no accessory placement while it reparents
    /// the view between the expanded and inline tab-bar containers. Prefer the
    /// compact layout during that undefined interval so a full-width player
    /// cannot be laid out inside the inline container for a transient frame.
    static func shouldUseInlineMiniPlayerLayout(
        placementIsInline: Bool?
    ) -> Bool {
        placementIsInline ?? true
    }
}

private struct NowPlayingExternalBackgroundKey: EnvironmentKey {
    static let defaultValue = false
}

private struct DismissNowPlayingActionKey: EnvironmentKey {
    static let defaultValue: (() -> Void)? = nil
}

struct NowPlayingDismissThenAction {
    let perform: (@escaping () -> Void) -> Void
}

private struct NowPlayingDismissThenActionKey: EnvironmentKey {
    static let defaultValue: NowPlayingDismissThenAction? = nil
}

extension EnvironmentValues {
    var nowPlayingBackgroundIsExternal: Bool {
        get { self[NowPlayingExternalBackgroundKey.self] }
        set { self[NowPlayingExternalBackgroundKey.self] = newValue }
    }

    var dismissNowPlayingAction: (() -> Void)? {
        get { self[DismissNowPlayingActionKey.self] }
        set { self[DismissNowPlayingActionKey.self] = newValue }
    }

    var dismissNowPlayingThenAction: NowPlayingDismissThenAction? {
        get { self[NowPlayingDismissThenActionKey.self] }
        set { self[NowPlayingDismissThenActionKey.self] = newValue }
    }
}

/// The system presentation owns sizing, safe areas and interactive dismissal.
/// Sheets use the native grabber; zoom presentations retain the player handle.
struct IOSNowPlayingPresentation<Content: View>: View {
    @Binding var isPresented: Bool
    var showsDismissIndicator = true
    var deferDismissCompletion: (@escaping () -> Void) -> Void
    @ViewBuilder var content: () -> Content
    @State private var isDismissing = false
    @Environment(\.nowPlayingBackgroundIsExternal) private var backgroundIsExternal

    var body: some View {
        GeometryReader { proxy in
            let isPad = UIDevice.current.userInterfaceIdiom == .pad
            ZStack(alignment: .top) {
                content()
                    .environment(\.dismissNowPlayingAction) { dismiss() }
                    .environment(\.dismissNowPlayingThenAction, NowPlayingDismissThenAction { completion in
                        dismiss(onDismissed: completion)
                    })

                // Phone: hide only the indicator bar's visuals. Keep its
                // invisible hit area and gestures, otherwise removing the
                // view also removes the top swipe-down-to-dismiss target.
                // iPad keeps its visible handle.
                if showsDismissIndicator {
                    Group {
                        if isPad {
                            indicator
                        } else {
                            Color.clear
                        }
                    }
                        .frame(width: isPad ? proxy.size.width : NowPlayingPresentationMetrics.indicatorHitWidth,
                               height: isPad || proxy.size.height > proxy.size.width ? 44 : NowPlayingPresentationMetrics.indicatorHitHeight,
                               alignment: .top)
                        .contentShape(Rectangle())
                        .padding(.top, isPad ? (proxy.size.height > proxy.size.width ? min(32, max(24, proxy.size.height * 0.04)) : NowPlayingSplitGeometry.verticalInset(height: proxy.size.height)) - 1 : 0)
                        .simultaneousGesture(
                            TapGesture().onEnded { dismiss() },
                            including: handleTapDismisses ? .all : .none
                        )
                        .simultaneousGesture(
                            DragGesture(minimumDistance: 8, coordinateSpace: .global)
                                .onEnded { value in
                                    guard NowPlayingPresentationMetrics.shouldDismiss(
                                        translation: value.translation.height,
                                        predictedTranslation: value.predictedEndTranslation.height
                                    ) else { return }
                                    dismiss()
                                },
                            including: isPad ? .none : .all
                        )
                        .accessibilityLabel("下拉关闭播放页")
                        .accessibilityAction(named: Text("关闭播放页")) { dismiss() }
                }
                #if os(iOS)
                if UIDevice.current.userInterfaceIdiom == .phone {
                    // Batch 4: the player is a modal cover, not a navigation
                    // push, so the system offers no left-edge swipe back.
                    // This 24pt strip covers only the portrait page margin
                    // (the portrait content inset is 24pt) and dismisses on
                    // a rightward swipe. simultaneousGesture keeps the
                    // cover's own vertical drag-to-dismiss working.
                    Color.clear
                        .frame(width: 24)
                        .frame(maxHeight: .infinity)
                        .contentShape(Rectangle())
                        .simultaneousGesture(
                            DragGesture(minimumDistance: 10, coordinateSpace: .global)
                                .onEnded { value in
                                    guard value.translation.width > 80,
                                          abs(value.translation.height) < 50 else { return}
                                    dismiss()
                                         }
                        )
                        .frame(maxWidth: .infinity, maxHeight:.infinity, alignment:.leading)
                        .accessibilityHidden(true)
                }
                #endif
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
        .ignoresSafeArea(.keyboard, edges: UIDevice.current.userInterfaceIdiom == .pad ? .bottom : [])
    }

    /// The zoom presentation (iOS 18+) closes by its own drag; before it the
    /// cover has no system gesture, so a tap on the handle closes it too.
    private var handleTapDismisses: Bool {
        if #available(iOS 18.0, *) { return backgroundIsExternal }
        return true
    }

    private var indicator: some View {
        Capsule()
            .fill(.white.opacity(UIDevice.current.userInterfaceIdiom == .pad ? 0.38 : 0.52))
            .frame(width: UIDevice.current.userInterfaceIdiom == .pad ? 44 : NowPlayingPresentationMetrics.indicatorWidth,
                   height: NowPlayingPresentationMetrics.indicatorHeight)
            .padding(.top, UIDevice.current.userInterfaceIdiom == .pad ? 1 : NowPlayingPresentationMetrics.indicatorTopSpacing)
            .accessibilityIdentifier("nowPlayingDismissIndicator")
    }

    private func dismiss(onDismissed completion: (() -> Void)? = nil) {
        guard !isDismissing else { return }
        isDismissing = true
        if let completion { deferDismissCompletion(completion) }
        isPresented = false
    }
}
#endif
