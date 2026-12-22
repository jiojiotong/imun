import SwiftUI

#if os(iOS) || os(tvOS)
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

    /// Drag-follow geometry for the phone swipe-down. One owner (this
    /// gesture) drives offset/scale/radius on every drag, so the follow
    /// animation cannot depend on whether the system zoom recognizer or
    /// the top strip happened to win the touch.
    static let dragStartMaxY: CGFloat = 140
    static let dragMinimumScale: CGFloat = 0.88
    static let dragCornerRadius: CGFloat = 36

    static func dragOffset(translation: CGFloat) -> CGFloat {
        max(0, translation)
    }

    static func dragScale(offset: CGFloat, height: CGFloat) -> CGFloat {
        let progress = min(1, max(0, offset) / max(1, height))
        return 1 - (1 - dragMinimumScale) * progress
    }

    static func dragRadius(offset: CGFloat) -> CGFloat {
        dragCornerRadius * min(1, max(0, offset) / 40)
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

/// Clip shape for the drag-follow surface. The layout rect is the safe
/// area; the backdrop inside ignores the safe area and paints the
/// physical screen. The clip therefore starts from that full-screen
/// rect and applies the same centre scale + vertical offset the
/// surface modifiers apply, so it never cuts the backdrop short at
/// rest and still rounds/reveals correctly mid-drag.
private struct DragSurfaceClipShape: Shape {
    var cornerRadius: CGFloat
    var scale: CGFloat
    var dragOffset: CGFloat
    var safeAreaInsets: EdgeInsets

    func path(in rect: CGRect) -> Path {
        let fullRect = CGRect(
            x: rect.minX - safeAreaInsets.leading,
            y: rect.minY - safeAreaInsets.top,
            width: rect.width + safeAreaInsets.leading + safeAreaInsets.trailing,
            height: rect.height + safeAreaInsets.top + safeAreaInsets.bottom
        )
        // scaleEffect scales about the layout rect's centre, then the
        // offset shifts down; mirror that transform on the full rect.
        let centre = CGPoint(
            x: rect.midX + (fullRect.midX - rect.midX) * scale,
            y: rect.midY + (fullRect.midY - rect.midY) * scale + dragOffset
        )
        let size = CGSize(width: fullRect.width * scale, height: fullRect.height * scale)
        let clipRect = CGRect(
            x: centre.x - size.width / 2,
            y: centre.y - size.height / 2,
            width: size.width,
            height: size.height
        )
        return RoundedRectangle(cornerRadius: cornerRadius, style: .continuous)
            .path(in: clipRect)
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
    @State private var dragOffset: CGFloat = 0
    @State private var dragBaseline: CGFloat?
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
                // tvOS: no drag handle, no tap-to-dismiss strip;
                // Menu (onExitCommand in the player) is back, and an
                // invisible strip at the top only traps Select.
                #if !os(tvOS)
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
                        .accessibilityLabel("下拉关闭播放页")
                        .accessibilityAction(named: Text("关闭播放页")) { dismiss() }
                }
                #endif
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
            .scaleEffect(NowPlayingPresentationMetrics.dragScale(offset: dragOffset, height: proxy.size.height))
            .offset(y: dragOffset)
            // Clip to the transformed full-screen rect, not the layout
            // (safe-area) rect: a plain RoundedRectangle clip here cut
            // the backdrop's ignoresSafeArea extension back to the safe
            // area, leaving a white status-bar strip on top and the
            // browsing page showing underneath at rest. At rest this
            // shape is exactly the physical screen; while dragging it
            // tracks the scaled/offset surface so the corners round
            // and the page below is revealed around it.
            .clipShape(DragSurfaceClipShape(
                cornerRadius: NowPlayingPresentationMetrics.dragRadius(offset: dragOffset),
                scale: NowPlayingPresentationMetrics.dragScale(offset: dragOffset, height: proxy.size.height),
                dragOffset: dragOffset,
                safeAreaInsets: proxy.safeAreaInsets
            ))
            #if os(iOS)
            .simultaneousGesture(
                DragGesture(minimumDistance: 8, coordinateSpace: .global)
                    .onChanged { value in
                        guard ownsDragDismiss,
                              value.startLocation.y <= NowPlayingPresentationMetrics.dragStartMaxY
                        else { return }
                        if dragBaseline == nil {
                            guard value.translation.height > abs(value.translation.width)
                            else { return }
                            dragBaseline = value.translation.height
                        }
                        dragOffset = NowPlayingPresentationMetrics.dragOffset(
                            translation: value.translation.height - (dragBaseline ?? 0)
                        )
                    }
                    .onEnded { value in
                        let baseline = dragBaseline ?? 0
                        dragBaseline = nil
                        guard ownsDragDismiss, dragOffset > 0 else { return }
                        if NowPlayingPresentationMetrics.shouldDismiss(
                            translation: value.translation.height - baseline,
                            predictedTranslation: value.predictedEndTranslation.height - baseline
                        ) {
                            withAnimation(.spring(response: 0.32, dampingFraction: 0.92)) {
                                dragOffset = proxy.size.height
                            }
                            DispatchQueue.main.asyncAfter(deadline: .now() + 0.2) { dismiss() }
                        } else {
                            withAnimation(.spring(response: 0.38, dampingFraction: 0.86)) {
                                dragOffset = 0
                            }
                        }
                    },
                including: ownsDragDismiss ? .all : .none
            )
            #endif
        }
        // Phone on iOS 18+: the drag above is the single owner of
        // swipe-down, so the system zoom recognizer must not also move
        // (or intermittently win) the surface. Programmatic dismissal
        // still zooms back into the mini player. Pre-18 the UIKit cover
        // pan owns the follow; iPad keeps the system handle.
        .interactiveDismissDisabled(ownsDragDismiss)
        .ignoresSafeArea(.keyboard, edges: UIDevice.current.userInterfaceIdiom == .pad ? .bottom : [])
    }

    private var ownsDragDismiss: Bool {
        guard UIDevice.current.userInterfaceIdiom == .phone else { return false }
        if #available(iOS 18.0, *) { return true }
        return false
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
