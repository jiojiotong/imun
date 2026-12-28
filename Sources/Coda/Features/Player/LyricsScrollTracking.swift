import SwiftUI

/// Keeps `isUserScrolling` true while the person scrolls a lyrics list by hand
/// and for a few seconds after it comes to rest, so follow-the-song auto
/// scrolling does not yank the list back mid-read.
///
/// Scroll phases see every input — touch, trackpad, mouse wheel, momentum —
/// and leave out programmatic `scrollTo` animations. A `DragGesture` only sees
/// pointer drags, which on macOS never fire for trackpad or wheel scrolling,
/// so it is kept only as the fallback for iOS 16–17.
private struct LyricsScrollTracking: ViewModifier {
    @Binding var isUserScrolling: Bool
    let onResume: () -> Void

    @State private var resumeTask: Task<Void, Never>?

    private static let holdDuration: Duration = .seconds(3)

    func body(content: Content) -> some View {
        Group {
            if #available(iOS 18, macOS 15, tvOS 18, *) {
                content.onScrollPhaseChange { _, phase in
                    #if os(tvOS)
                    // tvOS browsing is focus-driven and owned by the
                    // lyrics column's focus state machine. Focus
                    // scrolling must not arm the timed auto-resume:
                    // it would yank the list back to the playing line
                    // three seconds after the person stops moving
                    // focus, mid-read.
                    return
                    #else
                    switch phase {
                    case .interacting, .decelerating:
                        resumeTask?.cancel()
                        isUserScrolling = true
                    case .tracking:
                        // A touch that may still turn out to be a tap on a
                        // line, so it only holds a scroll already under way.
                        if isUserScrolling { resumeTask?.cancel() }
                    case .idle, .animating:
                        if isUserScrolling { scheduleResume() }
                    @unknown default:
                        break
                    }
                    #endif
                }
            } else {
                #if os(tvOS)
                // No drag fallback on tvOS: focus-driven scrolling
                // must not be read as a touch browse (and a remote
                // touch-surface swipe is focus movement, not drag).
                content
                #else
                content.simultaneousGesture(
                    DragGesture().onChanged { _ in
                        isUserScrolling = true
                        // UIScrollView can cancel SwiftUI's gesture after it
                        // takes over the pan on iOS 16–17. Do not rely on the
                        // onEnded callback to create the only resume timer.
                        scheduleResume()
                    }.onEnded { _ in
                        scheduleResume()
                    }
                )
                #endif
            }
        }
        .onPreferenceChange(LyricsScrollOffset.self) { _ in
            // Inertia is still manual browsing. Count the three seconds from
            // the last actual movement, not just from lifting the finger.
            if isUserScrolling { scheduleResume() }
        }
        .onDisappear {
            // The flag lives in the parent, which can outlive this list (lyrics
            // reloading on a track change), so clear it with the timer or it
            // stays stuck on and the list never follows the song again.
            resumeTask?.cancel()
            isUserScrolling = false
        }
    }

    private func scheduleResume() {
        #if os(tvOS)
        // No timed resume on tvOS; see the phase handler above.
        return
        #else
        resumeTask?.cancel()
        resumeTask = Task { @MainActor in
            try? await Task.sleep(for: Self.holdDuration)
            guard !Task.isCancelled else { return }
            guard isUserScrolling else { return }
            isUserScrolling = false
            onResume()
        }
        #endif
    }
}

extension View {
    /// Tracks manual scrolling of a lyrics list; see `LyricsScrollTracking`.
    /// `onResume` runs once the hold after a manual scroll runs out.
    func lyricsScrollTracking(
        isUserScrolling: Binding<Bool>,
        onResume: @escaping () -> Void = {}
    ) -> some View {
        modifier(LyricsScrollTracking(isUserScrolling: isUserScrolling, onResume: onResume))
    }
}

/// Read by the tracking modifier itself, so scroll frames do not re-render
/// the lyric column's entire row tree just to reset the idle timer.
struct LyricsScrollOffset: PreferenceKey {
    static let defaultValue: CGFloat? = nil

    static func reduce(value: inout CGFloat?, nextValue: () -> CGFloat?) {
        value = nextValue() ?? value
    }
}
