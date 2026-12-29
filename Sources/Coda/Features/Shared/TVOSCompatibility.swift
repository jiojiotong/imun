import SwiftUI

extension View {
    /// tvOS has no pointer hover; focus is the highlight. `hoverEffect`
    /// is the system focus lift on tvOS, so plain-style buttons and
    /// navigation links get a visible focused state without changing
    /// the iOS/macOS appearance (where this is a no-op).
    @ViewBuilder
    func tvFocusLift(cornerRadius: CGFloat = 18) -> some View {
        #if os(tvOS)
        modifier(TVFocusRing(cornerRadius: cornerRadius))
            .hoverEffect(.lift)
        #else
        self
        #endif
    }

    /// Long read-only text (disclaimer clauses, license documents)
    /// has no focusable content, so a tvOS ScrollView holding only
    /// text can never be scrolled with the remote. Making each
    /// block a focus stop lets up/down walk the text and scrolls
    /// it into view; the platter shows which block is focused.
    /// No-op on iOS/macOS, where touch/wheel scroll the text.
    @ViewBuilder
    func tvFocusableText() -> some View {
        #if os(tvOS)
        modifier(TVFocusableText())
        #else
        self
        #endif
    }

    /// Cap and centre reading/form content on the TV: a settings
    /// Form or login field stretched across 1920pt puts the toggle
    /// a room away from its label and wastes the overscan-safe
    /// area. Shelves and song lists stay full width. No-op off
    /// tvOS, where the window already bounds the content.
    @ViewBuilder
    func tvContentWidth(_ maxWidth: CGFloat) -> some View {
        #if os(tvOS)
        frame(maxWidth: maxWidth)
            .frame(maxWidth: .infinity)
        #else
        self
        #endif
    }

    /// Visible focus ring for custom-background text fields, whose
    /// plain style draws no tvOS focus platter of its own. Driven
    /// by the field's FocusState; no-op off tvOS.
    @ViewBuilder
    func tvFocusStroke(_ isFocused: Bool, cornerRadius: CGFloat = 12) -> some View {
        #if os(tvOS)
        overlay {
            // Dual ring: white outer + ink inner stays visible on
            // warm-white pages and on dark artwork alike.
            RoundedRectangle(cornerRadius: cornerRadius, style: .continuous)
                .strokeBorder(Color.white.opacity(isFocused ? 1 : 0), lineWidth: 10)
            RoundedRectangle(cornerRadius: cornerRadius, style: .continuous)
                .strokeBorder(Theme.accentDeep.opacity(isFocused ? 1 : 0), lineWidth: 5)
                .allowsHitTesting(false)
        }
        #else
        self
        #endif
    }
}

#if os(tvOS)
/// The TV cursor. System lift alone was invisible at 3 metres on
/// warm-white cards (user report): every focusable stop now also
/// gets a dual ring (10pt white outer, 5pt ink inner — visible on
/// light pages and dark artwork), a light fill, 1.03 scale and a
/// shadow. Selection stays a filled ink capsule; focus is the ring.
private struct TVFocusRing: ViewModifier {
    let cornerRadius: CGFloat
    // FocusState bound to the wrapped control itself: reading
    // \.isFocused in this ancestor modifier never fires (it
    // reports the nearest focusable *ancestor*, not descendants).
    @FocusState private var isFocused: Bool
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    func body(content: Content) -> some View {
        content
            .focused($isFocused)
            .background {
                RoundedRectangle(cornerRadius: cornerRadius, style: .continuous)
                    .fill(Color.primary.opacity(isFocused ? 0.08 : 0))
                    .allowsHitTesting(false)
            }
            .overlay {
                RoundedRectangle(cornerRadius: cornerRadius, style: .continuous)
                    .strokeBorder(Color.white.opacity(isFocused ? 1 : 0), lineWidth: 14)
                    .allowsHitTesting(false)
                RoundedRectangle(cornerRadius: cornerRadius, style: .continuous)
                    .strokeBorder(Theme.accentDeep.opacity(isFocused ? 1 : 0), lineWidth: 7)
                    .allowsHitTesting(false)
            }
            .opacity(isFocused ? 1 : 0.82)
            .scaleEffect(isFocused && !reduceMotion ? 1.06 : 1)
            .shadow(color: .black.opacity(isFocused ? 0.4 : 0), radius: 18, y: 8)
            .animation(reduceMotion ? nil : .easeOut(duration: 0.15), value: isFocused)
    }
}

private struct TVFocusableText: ViewModifier {
    @FocusState private var isFocused: Bool

    func body(content: Content) -> some View {
        content
            .padding(.horizontal, 12)
            .padding(.vertical, 8)
            .background {
                RoundedRectangle(cornerRadius: 12, style: .continuous)
                    .fill(Color.primary.opacity(isFocused ? 0.14 : 0))
            }
            .focusable()
            .focused($isFocused)
    }
}

/// Ellipsis label for the explicit "more actions" Menu that
/// replaces long-press context menus on tvOS: the remote has no
/// discoverable long-press affordance in a list, so row actions
/// get a real focus stop to the right of the row.
struct TVMoreActionsLabel: View {
    var body: some View {
        Image(systemName: "ellipsis")
            .font(.system(size: 17, weight: .semibold))
            .foregroundStyle(.secondary)
            .frame(width: 48, height: 48)
            .background(Circle().fill(Color.primary.opacity(0.08)))
            .contentShape(Circle())
    }
}
#endif

#if os(tvOS)
/// Slider replacement for tvOS, which has no `Slider`: a focusable
/// minus/plus pair around a monochrome level bar. Each press moves
/// one step; the buttons are the focus stops, so left/right remote
/// presses keep moving focus instead of being trapped by the control.
struct TVStepControl: View {
    @Binding var value: Double
    let range: ClosedRange<Double>
    let step: Double
    let accessibilityLabelText: String
    let valueText: String

    private var fraction: Double {
        let span = range.upperBound - range.lowerBound
        guard span > 0, value.isFinite else { return 0 }
        return min(1, max(0, (value - range.lowerBound) / span))
    }

    var body: some View {
        HStack(spacing: 16) {
            // Guard, never disable: reaching the bound while this
            // button holds focus would drop focus entirely if the
            // button disabled itself. Dimming shows the bound.
            stepButton(systemImage: "minus", label: "减小") {
                guard value > range.lowerBound else { return }
                value = max(range.lowerBound, value - step)
            }
            .opacity(value <= range.lowerBound ? 0.35 : 1)

            GeometryReader { geometry in
                ZStack(alignment: .leading) {
                    Capsule().fill(Color.primary.opacity(0.16))
                    Capsule().fill(Color.primary)
                        .frame(width: max(6, geometry.size.width * fraction))
                }
            }
            .frame(height: 6)

            stepButton(systemImage: "plus", label: "增大") {
                guard value < range.upperBound else { return }
                value = min(range.upperBound, value + step)
            }
            .opacity(value >= range.upperBound ? 0.35 : 1)
        }
        .accessibilityElement(children: .contain)
        .accessibilityLabel(accessibilityLabelText)
        .accessibilityValue(valueText)
    }

    private func stepButton(systemImage: String, label: String,
                            action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Image(systemName: systemImage)
                .font(.system(size: 17, weight: .semibold))
                .frame(width: 52, height: 52)
                .background(Circle().fill(Color.primary.opacity(0.10)))
                .contentShape(Circle())
        }
        .buttonStyle(.plain)
        .tvFocusLift()
        .accessibilityLabel(label)
    }
}
#endif

#if os(iOS) || os(tvOS)
import UIKit

extension UIDevice {
    /// Layout decisions written for the iPad's regular-width floating
    /// sidebar also describe the TV: 1920pt wide, sidebar overlay,
    /// docked player bar. Phone-specific checks stay `.phone`.
    var isPadOrTV: Bool {
        userInterfaceIdiom == .pad || userInterfaceIdiom == .tv
    }
}
#endif
